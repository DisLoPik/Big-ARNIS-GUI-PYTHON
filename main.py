# ALL CODE IN THIS FILE IS ORIGINAL AND CREATED BY DISLOPIK (ADAPTED FOR GUI). 
# ANY SIMILARITY TO OTHER CODE IS PURELY COINCIDENTAL.
# GNU AGPLv3

import subprocess
import shutil
import math
import time
import csv
import threading
import queue
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
import tkinter as tk
from tkinter import filedialog, messagebox

try:
    import customtkinter as ctk
except ImportError:
    raise ImportError("Please install customtkinter: pip install customtkinter")

try:
    from global_land_mask import globe
    LAND_MASK_AVAILABLE = True
except ImportError:
    LAND_MASK_AVAILABLE = False


# ================= GENERATOR LOGIC =================


class ArnisGenerator:
    def __init__(self, settings, log_queue, progress_queue, confirm_callback):
        self.settings = settings
        self.log_queue = log_queue
        self.progress_queue = progress_queue
        self.confirm_callback = confirm_callback
        
        self.print_lock = Lock()
        self.merge_lock = Lock()
        self.log_lock = Lock()
        self.is_cancelled = False

    def log(self, message):
        self.log_queue.put(message)

    def set_progress(self, current, total):
        self.progress_queue.put((current, total))

    def meters_per_degree_lon(self, lat):
        return 111320 * math.cos(math.radians(lat))

    def meters_per_degree_lat(self):
        return 111320

    def format_time(self, seconds):
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}h {m}m"

    def format_size(self, gb):
        return f"{gb / 1024:.2f} TB" if gb >= 1024 else f"{gb:.2f} GB"

    def build_command(self, output, west, south, east, north):
        return [
            str(self.settings["ARNIS_EXE"]),
            "--bbox", f"{south},{west},{north},{east}",
            "--output-dir", str(output),
            "--scale", str(self.settings["SCALE"]),
            "--terrain",
            "--interior", "false",
            "--roof", "true",
            "--timeout", "600",
        ]

    def get_tiles(self):
        tiles = []
        x = 0
        lon = self.settings["WEST"]

        while lon < self.settings["EAST"]:
            y = 1
            lat = self.settings["SOUTH"]

            while lat < self.settings["NORTH"]:
                tile_west = lon
                tile_east = min(lon + self.settings["STEP_LON"], self.settings["EAST"])
                tile_south = lat
                tile_north = min(lat + self.settings["STEP_LAT"], self.settings["NORTH"])

                tile_name = f"{x}_{y}"
                center_lat = (tile_south + tile_north) / 2

                offset_x_blocks = round(((tile_west - self.settings["WEST"]) * self.meters_per_degree_lon(center_lat)) * self.settings["SCALE"])
                offset_z_blocks = round(((tile_south - self.settings["SOUTH"]) * self.meters_per_degree_lat()) * self.settings["SCALE"])

                offset_region_x = round(offset_x_blocks / 512)
                offset_region_z = round(offset_z_blocks / 512)

                tiles.append({
                    "name": tile_name,
                    "x": x,
                    "y": y,
                    "west": tile_west,
                    "east": tile_east,
                    "south": tile_south,
                    "north": tile_north,
                    "offset_region_x": offset_region_x,
                    "offset_region_z": offset_region_z,
                })

                y += 1
                lat += self.settings["STEP_LAT"]
            x += 1
            lon += self.settings["STEP_LON"]
        return tiles

    def load_ocean_cache(self):
        cache = {}
        cache_file = self.settings["OCEAN_CACHE_FILE"]
        if not cache_file.exists():
            return cache
        with cache_file.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cache[row["tile"]] = {
                    "ocean_percent": float(row["ocean_percent"]),
                    "skip": row["skip"].lower() == "true",
                }
        return cache

    def save_ocean_cache(self, tile_name, ocean_percent, should_skip):
        cache_file = self.settings["OCEAN_CACHE_FILE"]
        new_file = not cache_file.exists()
        with cache_file.open("a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["tile", "ocean_percent", "skip"])
            writer.writerow([tile_name, ocean_percent, should_skip])

    def ocean_percent_for_tile(self, tile):
        if not LAND_MASK_AVAILABLE:
            return 0.0

        water_hits = 0
        total = 0
        grid = self.settings["OCEAN_SAMPLE_GRID"]

        for row in range(grid):
            for col in range(grid):
                lat = tile["south"] + ((row + 0.5) / grid) * (tile["north"] - tile["south"])
                lon = tile["west"] + ((col + 0.5) / grid) * (tile["east"] - tile["west"])
                if not globe.is_land(lat, lon):
                    water_hits += 1
                total += 1
        return water_hits / total

    def apply_ocean_skipping(self, tiles):
        if not self.settings["SKIP_OCEAN_TILES"]:
            return tiles, 0

        if not LAND_MASK_AVAILABLE:
            self.log("WARNING: global-land-mask not installed. Ocean skipping disabled.")
            return tiles, 0

        cache = self.load_ocean_cache()
        kept = []
        skipped_count = 0

        self.log("Checking tiles for ocean coverage...")
        for i, tile in enumerate(tiles, start=1):
            if self.is_cancelled:
                break

            tile_name = tile["name"]
            if tile_name in cache:
                ocean_percent = cache[tile_name]["ocean_percent"]
                should_skip = cache[tile_name]["skip"]
            else:
                ocean_percent = self.ocean_percent_for_tile(tile)
                should_skip = ocean_percent >= self.settings["OCEAN_THRESHOLD"]
                self.save_ocean_cache(tile_name, ocean_percent, should_skip)

            tile["ocean_percent"] = ocean_percent
            if should_skip:
                skipped_count += 1
                self.log_status(tile_name, "ocean_skipped", f"{ocean_percent * 100:.1f}% ocean")
            else:
                kept.append(tile)

            if i % 100 == 0:
                self.log(f"Ocean checked: {i}/{len(tiles)}")

        return kept, skipped_count

    def estimate(self, total_tiles, runnable_tiles):
        workers = max(self.settings["PARALLEL_WORKERS"], 1)
        total_time = (runnable_tiles * self.settings["AVG_TILE_TIME_SEC"]) / workers
        area_deg = (self.settings["EAST"] - self.settings["WEST"]) * (self.settings["NORTH"] - self.settings["SOUTH"])
        estimated_gb = area_deg * 20 * (self.settings["SCALE"] / 0.2) ** 2
        if total_tiles > 0:
            estimated_gb *= runnable_tiles / total_tiles
        return total_time, estimated_gb

    def log_status(self, tile_name, status, message=""):
        with self.log_lock:
            log_file = self.settings["LOG_FILE"]
            log_file.parent.mkdir(parents=True, exist_ok=True)
            new_file = not log_file.exists()
            with log_file.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if new_file:
                    writer.writerow(["tile", "status", "message", "time"])
                writer.writerow([tile_name, status, message, time.strftime("%Y-%m-%d %H:%M:%S")])

    def is_done(self, tile_name):
        return (self.settings["DONE_FOLDER"] / tile_name).exists()

    def process_tile(self, tile, index, total):
        if self.is_cancelled:
            return tile["name"], "cancelled"

        tile_name = tile["name"]
        if self.is_done(tile_name):
            return tile_name, "skipped"

        output_folder = self.settings["WORK_FOLDER"] / tile_name
        if output_folder.exists():
            shutil.rmtree(output_folder)

        cmd = self.build_command(output_folder, tile["west"], tile["south"], tile["east"], tile["north"])

        with self.print_lock:
            ocean_info = tile.get("ocean_percent", 0) * 100
            self.log(f"[{index}/{total}] Generating {tile_name} ({ocean_info:.1f}% ocean)")

        # Suppress command window popping up on Windows
        startupinfo = None
        if subprocess.os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        result = subprocess.run(cmd, startupinfo=startupinfo)

        if result.returncode != 0:
            self.log_status(tile_name, "failed", f"Arnis error code {result.returncode}")
            return tile_name, "failed"

        if self.settings["AUTO_MERGE_MCA"]:
            try:
                self.merge_mca_regions(output_folder, tile["offset_region_x"], tile["offset_region_z"])
            except Exception as e:
                self.log_status(tile_name, "merge_failed", str(e))
                return tile_name, "merge_failed"

        done_folder = self.settings["DONE_FOLDER"] / tile_name
        if done_folder.exists():
            shutil.rmtree(done_folder)

        if self.settings["DELETE_TEMP_AFTER_MERGE"]:
            done_folder.mkdir(parents=True, exist_ok=True)
            marker = done_folder / "done.txt"
            marker.write_text("Tile Generated.\n", encoding="utf-8")
            shutil.rmtree(output_folder, ignore_errors=True)
        else:
            shutil.move(str(output_folder), str(done_folder))

        self.log_status(tile_name, "done")
        return tile_name, "done"

    def copy_level_files_once(self, tile_world):
        master = self.settings["MASTER_WORLD"]
        master.mkdir(parents=True, exist_ok=True)
        for filename in ["level.dat", "session.lock"]:
            src = tile_world / filename
            dst = master / filename
            if src.exists() and not dst.exists():
                shutil.copy2(src, dst)

    def merge_mca_regions(self, tile_world, offset_rx, offset_rz):
        src_region = tile_world / "region"
        dst_region = self.settings["MASTER_WORLD"] / "region"
        if not src_region.exists():
            raise RuntimeError("No region folder found in generated tile.")

        dst_region.mkdir(parents=True, exist_ok=True)
        with self.merge_lock:
            self.copy_level_files_once(tile_world)
            for file in src_region.glob("r.*.*.mca"):
                parts = file.stem.split(".")
                old_rx = int(parts[1])
                old_rz = int(parts[2])
                new_rx = old_rx + offset_rx
                new_rz = old_rz + offset_rz
                dst = dst_region / f"r.{new_rx}.{new_rz}.mca"
                if dst.exists():
                    with self.print_lock:
                        self.log(f"WARNING: Overwriting existing region {dst.name}")
                shutil.copy2(file, dst)

    def run(self):
        try:
            self.settings["WORK_FOLDER"].mkdir(parents=True, exist_ok=True)
            self.settings["DONE_FOLDER"].mkdir(parents=True, exist_ok=True)
            self.settings["MASTER_WORLD"].mkdir(parents=True, exist_ok=True)

            self.log("Gathering tiles...")
            all_tiles = self.get_tiles()
            runnable_tiles, ocean_skipped = self.apply_ocean_skipping(all_tiles)
            
            if self.is_cancelled:
                self.log("Process cancelled by user.")
                return

            total_time, estimated_gb = self.estimate(len(all_tiles), len(runnable_tiles))

            # Trigger popup for confirmation
            estimate_msg = (
                f"Total tiles (Before ocean skip): {len(all_tiles)}\n"
                f"Ocean-skipped tiles: {ocean_skipped}\n"
                f"Tiles to generate: {len(runnable_tiles)}\n"
                f"Estimated time: {self.format_time(total_time)}\n"
                f"Estimated space: {self.format_size(estimated_gb)}\n\n"
                "Do you want to proceed?"
            )
            
            if not self.confirm_callback(estimate_msg):
                self.log("Cancelled by user.")
                return

            self.log("Starting generation...")
            completed, failed, skipped = 0, 0, 0
            total = len(runnable_tiles)

            with ThreadPoolExecutor(max_workers=self.settings["PARALLEL_WORKERS"]) as executor:
                futures = {}
                for i, tile in enumerate(runnable_tiles, start=1):
                    future = executor.submit(self.process_tile, tile, i, total)
                    futures[future] = tile

                for future in as_completed(futures):
                    if self.is_cancelled:
                        break
                        
                    tile_name, status = future.result()
                    if status == "done":
                        completed += 1
                    elif status == "skipped":
                        skipped += 1
                    elif status == "cancelled":
                        pass
                    else:
                        failed += 1

                    finished = completed + failed + skipped
                    self.set_progress(finished, total)

            if self.is_cancelled:
                self.log("\n========== CANCELLED ==========")
            else:
                self.log("\n========== FINISHED ==========")
                
            self.log(f"Done: {completed} | Skipped: {skipped} | Failed: {failed}")
            self.set_progress(1, 1) # Force 100% at end

        except Exception as e:
            self.log(f"CRITICAL ERROR: {str(e)}")
        finally:
            self.log("Worker thread closed.")


# ================= GUI APPLICATION =================

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

class ArnisApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Arnis World Generator")
        self.geometry("950x750")
        
        # Concurrency tools
        self.log_queue = queue.Queue()
        self.progress_queue = queue.Queue()
        self.generator = None
        self.worker_thread = None

        self.create_widgets()
        self.check_queues()

    def create_widgets(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)

        # ====== MAIN SCROLLABLE SETTINGS AREA ======
        self.scroll_frame = ctk.CTkScrollableFrame(self)
        self.scroll_frame.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.scroll_frame.grid_columnconfigure(1, weight=1)

        row_idx = 0
        self.inputs = {}

        # Helpers for UI creation
        def add_header(text):
            nonlocal row_idx
            lbl = ctk.CTkLabel(self.scroll_frame, text=text, font=ctk.CTkFont(size=16, weight="bold"))
            lbl.grid(row=row_idx, column=0, columnspan=3, sticky="w", pady=(20, 5))
            row_idx += 1

        def add_file_row(label, key, default="", is_dir=False, is_save=False):
            nonlocal row_idx
            ctk.CTkLabel(self.scroll_frame, text=label).grid(row=row_idx, column=0, sticky="w", pady=5)
            entry = ctk.CTkEntry(self.scroll_frame)
            entry.insert(0, default)
            entry.grid(row=row_idx, column=1, sticky="ew", padx=5, pady=5)
            
            def browse():
                if is_dir:
                    path = filedialog.askdirectory()
                elif is_save:
                    path = filedialog.asksaveasfilename(defaultextension=".csv")
                else:
                    path = filedialog.askopenfilename()
                if path:
                    entry.delete(0, tk.END)
                    entry.insert(0, path)

            btn = ctk.CTkButton(self.scroll_frame, text="Browse", width=60, command=browse)
            btn.grid(row=row_idx, column=2, padx=5, pady=5)
            self.inputs[key] = entry
            row_idx += 1

        def add_numeric_row(label, key, default):
            nonlocal row_idx
            ctk.CTkLabel(self.scroll_frame, text=label).grid(row=row_idx, column=0, sticky="w", pady=5)
            entry = ctk.CTkEntry(self.scroll_frame)
            entry.insert(0, str(default))
            entry.grid(row=row_idx, column=1, sticky="ew", padx=5, pady=5, columnspan=2)
            self.inputs[key] = entry
            row_idx += 1

        def add_bool_row(label, key, default=True):
            nonlocal row_idx
            var = tk.BooleanVar(value=default)
            chk = ctk.CTkCheckBox(self.scroll_frame, text=label, variable=var)
            chk.grid(row=row_idx, column=0, columnspan=3, sticky="w", pady=5)
            self.inputs[key] = var
            row_idx += 1

        # --- SECTION: Paths ---
        add_header("File & Folder Paths")
        add_file_row("Arnis EXE:", "ARNIS_EXE", r"C:\Path\To\arnis.exe")
        add_file_row("Work Folder:", "WORK_FOLDER", r"C:\Path\To\Work", is_dir=True)
        add_file_row("Done Folder:", "DONE_FOLDER", r"C:\Path\To\Done", is_dir=True)
        add_file_row("Master World:", "MASTER_WORLD", r"C:\Path\To\Final", is_dir=True)
        add_file_row("Log File (CSV):", "LOG_FILE", r"C:\Path\To\progress.csv", is_save=True)
        add_file_row("Ocean Cache (CSV):", "OCEAN_CACHE_FILE", r"C:\Path\To\ocean_cache.csv", is_save=True)

        # --- SECTION: Coordinates & Scale ---
        add_header("Coordinates & Scale")
        add_numeric_row("West (-180 to 180):", "WEST", -170)
        add_numeric_row("East (-180 to 180):", "EAST", -50)
        add_numeric_row("South (-90 to 90):", "SOUTH", 10)
        add_numeric_row("North (-90 to 90):", "NORTH", 75)
        add_numeric_row("Step Longitude:", "STEP_LON", 1.0)
        add_numeric_row("Step Latitude:", "STEP_LAT", 1.0)
        add_numeric_row("Scale:", "SCALE", 0.015)

        # --- SECTION: Performance & Ocean ---
        add_header("Performance & Generation")
        add_numeric_row("Parallel Workers:", "PARALLEL_WORKERS", 2)
        add_numeric_row("Avg Tile Time (sec):", "AVG_TILE_TIME_SEC", 120)
        
        add_bool_row("Skip Ocean Tiles", "SKIP_OCEAN_TILES", True)
        add_numeric_row("Ocean Threshold (0.0 - 1.0):", "OCEAN_THRESHOLD", 0.60)
        add_numeric_row("Ocean Sample Grid:", "OCEAN_SAMPLE_GRID", 7)

        # --- SECTION: Experimental ---
        add_header("Experimental Features")
        add_bool_row("Auto Merge MCA (Can cause errors!)", "AUTO_MERGE_MCA", False)
        add_bool_row("Delete Temp After Merge", "DELETE_TEMP_AFTER_MERGE", False)


        # ====== BOTTOM LOG / PROGRESS AREA ======
        self.bottom_frame = ctk.CTkFrame(self)
        self.bottom_frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0,10))
        self.bottom_frame.grid_columnconfigure(0, weight=1)

        # Progress bar
        self.progress_bar = ctk.CTkProgressBar(self.bottom_frame)
        self.progress_bar.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(10,5))
        self.progress_bar.set(0)

        # Log Textbox
        self.log_box = ctk.CTkTextbox(self.bottom_frame, height=150, state="disabled")
        self.log_box.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=10, pady=5)

        # Buttons
        self.btn_start = ctk.CTkButton(self.bottom_frame, text="Start Generation", command=self.start_generation, fg_color="green", hover_color="darkgreen")
        self.btn_start.grid(row=2, column=0, sticky="e", padx=(10,5), pady=10)

        self.btn_cancel = ctk.CTkButton(self.bottom_frame, text="Cancel", command=self.cancel_generation, fg_color="red", hover_color="darkred", state="disabled")
        self.btn_cancel.grid(row=2, column=1, sticky="w", padx=(5,10), pady=10)


    def append_log(self, msg):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def check_queues(self):
        """Poll the queues to safely update the GUI from the worker thread."""
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.append_log(msg)
        except queue.Empty:
            pass

        try:
            while True:
                current, total = self.progress_queue.get_nowait()
                if total > 0:
                    self.progress_bar.set(current / total)
        except queue.Empty:
            pass

        # If thread finished, reset buttons
        if self.worker_thread and not self.worker_thread.is_alive():
            self.btn_start.configure(state="normal")
            self.btn_cancel.configure(state="disabled")

        self.after(100, self.check_queues)

    def extract_settings(self):
        """Reads all UI inputs and converts them to the correct Python types."""
        try:
            s = {
                "ARNIS_EXE": Path(self.inputs["ARNIS_EXE"].get()),
                "WEST": float(self.inputs["WEST"].get()),
                "EAST": float(self.inputs["EAST"].get()),
                "SOUTH": float(self.inputs["SOUTH"].get()),
                "NORTH": float(self.inputs["NORTH"].get()),
                "STEP_LON": float(self.inputs["STEP_LON"].get()),
                "STEP_LAT": float(self.inputs["STEP_LAT"].get()),
                "SCALE": float(self.inputs["SCALE"].get()),
                "PARALLEL_WORKERS": int(self.inputs["PARALLEL_WORKERS"].get()),
                "AVG_TILE_TIME_SEC": int(self.inputs["AVG_TILE_TIME_SEC"].get()),
                "WORK_FOLDER": Path(self.inputs["WORK_FOLDER"].get()),
                "DONE_FOLDER": Path(self.inputs["DONE_FOLDER"].get()),
                "MASTER_WORLD": Path(self.inputs["MASTER_WORLD"].get()),
                "SKIP_OCEAN_TILES": self.inputs["SKIP_OCEAN_TILES"].get(),
                "OCEAN_THRESHOLD": float(self.inputs["OCEAN_THRESHOLD"].get()),
                "OCEAN_SAMPLE_GRID": int(self.inputs["OCEAN_SAMPLE_GRID"].get()),
                "LOG_FILE": Path(self.inputs["LOG_FILE"].get()),
                "OCEAN_CACHE_FILE": Path(self.inputs["OCEAN_CACHE_FILE"].get()),
                "AUTO_MERGE_MCA": self.inputs["AUTO_MERGE_MCA"].get(),
                "DELETE_TEMP_AFTER_MERGE": self.inputs["DELETE_TEMP_AFTER_MERGE"].get()
            }
            return s
        except ValueError as e:
            messagebox.showerror("Invalid Input", f"Please check your number fields.\nError: {str(e)}")
            return None

    def confirm_estimate(self, msg):
        """Triggers a native Windows/Tkinter message box for confirmation."""
        return messagebox.askyesno("Generation Estimate", msg)

    def start_generation(self):
        settings = self.extract_settings()
        if not settings:
            return

        self.btn_start.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.progress_bar.set(0)
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

        if not LAND_MASK_AVAILABLE and settings["SKIP_OCEAN_TILES"]:
            self.append_log("WARNING: 'global-land-mask' not installed. Ocean skipping will be ignored.")

        self.generator = ArnisGenerator(
            settings=settings,
            log_queue=self.log_queue,
            progress_queue=self.progress_queue,
            confirm_callback=self.confirm_estimate
        )

        self.worker_thread = threading.Thread(target=self.generator.run, daemon=True)
        self.worker_thread.start()

    def cancel_generation(self):
        if self.generator:
            self.generator.is_cancelled = True
            self.append_log("Cancelling... Please wait for current active tiles to finish.")
            self.btn_cancel.configure(state="disabled")

if __name__ == "__main__":
    app = ArnisApp()
    app.mainloop()