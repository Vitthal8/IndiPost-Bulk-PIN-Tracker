"""
India Bulk PIN Code Finder  v3.0
Features:
  • CustomTkinter dark/light GUI
  • Concurrent fetching (up to 50 threads)
  • SQLite cache  → skip already-fetched PINs (instant)
  • Auto-save CSV after every search  (data/ folder)
  • Search history log  (History tab)
  • Live filter bar on results table
"""

import customtkinter as ctk
from tkinter import ttk, messagebox, filedialog
import requests
import threading
import csv
import time
import sqlite3
import os
import json
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from queue import Queue, Empty
from pathlib import Path

# ── Theme ──────────────────────────────────────────────────────────────────────
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# ── Constants ──────────────────────────────────────────────────────────────────
MAX_WORKERS     = 20
RETRY_LIMIT     = 3
RETRY_DELAY     = 1.0
REQUEST_TIMEOUT = 10
BATCH_SIZE      = 500

# ── Data directory (sits next to the .exe / .py) ──────────────────────────────
BASE_DIR     = Path(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR     = BASE_DIR / "data"
DB_PATH      = DATA_DIR / "pincache.db"
HISTORY_PATH = DATA_DIR / "history.json"
DATA_DIR.mkdir(exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
#  Database helpers
# ══════════════════════════════════════════════════════════════════════════════

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pin_cache (
            pin         TEXT NOT NULL,
            name        TEXT,
            branch_type TEXT,
            district    TEXT,
            state       TEXT,
            circle      TEXT,
            status      TEXT,
            fetched_at  TEXT,
            PRIMARY KEY (pin, name)
        )
    """)
    conn.commit()
    return conn


def cache_lookup(conn: sqlite3.Connection, pins: list) -> dict:
    if not pins:
        return {}
    placeholders = ",".join("?" * len(pins))
    rows = conn.execute(
        f"SELECT pin,name,branch_type,district,state,circle,status "
        f"FROM pin_cache WHERE pin IN ({placeholders})",
        pins
    ).fetchall()
    result = {}
    for r in rows:
        result.setdefault(r[0], []).append(r)
    return result


def cache_save(conn: sqlite3.Connection, rows: list):
    now = datetime.now().isoformat(timespec="seconds")
    conn.executemany(
        """INSERT OR REPLACE INTO pin_cache
           (pin,name,branch_type,district,state,circle,status,fetched_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], now) for r in rows]
    )
    conn.commit()


# ══════════════════════════════════════════════════════════════════════════════
#  History helpers
# ══════════════════════════════════════════════════════════════════════════════

def history_load() -> list:
    if HISTORY_PATH.exists():
        try:
            return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def history_append(entry: dict):
    records = history_load()
    records.insert(0, entry)
    HISTORY_PATH.write_text(
        json.dumps(records[:200], indent=2, ensure_ascii=False),
        encoding="utf-8"
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Main Application
# ══════════════════════════════════════════════════════════════════════════════

class PinFinderApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("India Bulk PIN Code Finder  v3")
        self.geometry("1150x800")
        self.minsize(960, 640)

        self._conn             = db_connect()
        self._results_queue    = Queue()
        self._stop_event       = threading.Event()
        self._running          = False
        self._all_rows         = []   # master list for filter/sort
        self._sort_reverse     = {}

        self._build_ui()
        self._poll_results()
        self._refresh_history_tab()

    # ══════════════════════════════════════════════════════════════════════════
    #  UI
    # ══════════════════════════════════════════════════════════════════════════

    def _build_ui(self):
        # ── top bar ──
        top = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        top.pack(fill="x", padx=16, pady=(14, 0))
        ctk.CTkLabel(top, text="🇮🇳  India Bulk PIN Code Finder",
                     font=ctk.CTkFont("Segoe UI", 22, "bold")).pack(side="left")
        self.theme_btn = ctk.CTkButton(top, text="☀  Light", width=100,
                                       command=self._toggle_theme)
        self.theme_btn.pack(side="right", padx=(8, 0))
        ctk.CTkButton(top, text="🗄  Open Data Folder", width=150,
                      command=lambda: os.startfile(str(DATA_DIR))).pack(side="right")

        # ── input card ──
        card = ctk.CTkFrame(self, corner_radius=12)
        card.pack(fill="x", padx=16, pady=10)

        ctk.CTkLabel(card, text="Enter PIN Codes  (one per line or comma-separated)",
                     font=ctk.CTkFont("Segoe UI", 13)).pack(anchor="w", padx=14, pady=(10, 4))
        self.pin_input = ctk.CTkTextbox(card, height=100,
                                        font=ctk.CTkFont("Courier New", 13))
        self.pin_input.pack(fill="x", padx=14, pady=(0, 8))

        # controls row
        ctrl = ctk.CTkFrame(card, fg_color="transparent")
        ctrl.pack(fill="x", padx=14, pady=(0, 4))
        ctk.CTkLabel(ctrl, text="Threads:",
                     font=ctk.CTkFont("Segoe UI", 12)).pack(side="left")
        self.workers_var   = ctk.IntVar(value=MAX_WORKERS)
        self.workers_label = ctk.CTkLabel(ctrl, text=str(MAX_WORKERS), width=28,
                                          font=ctk.CTkFont("Segoe UI", 12, "bold"))
        self.workers_label.pack(side="left", padx=(4, 0))
        ctk.CTkSlider(ctrl, from_=1, to=50, number_of_steps=49,
                      variable=self.workers_var, command=self._on_slider,
                      width=180).pack(side="left", padx=8)
        self.use_cache_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(ctrl, text="Use cache (skip already-fetched PINs)",
                        variable=self.use_cache_var,
                        font=ctk.CTkFont("Segoe UI", 12)).pack(side="left", padx=16)

        # buttons row
        btn = ctk.CTkFrame(card, fg_color="transparent")
        btn.pack(fill="x", padx=14, pady=(4, 12))
        self.search_btn = ctk.CTkButton(btn, text="⚡  Search All PINs",
                                        fg_color="#22c55e", hover_color="#16a34a",
                                        font=ctk.CTkFont("Segoe UI", 13, "bold"),
                                        width=170, command=self.start_search)
        self.search_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = ctk.CTkButton(btn, text="⏹  Stop",
                                      fg_color="#ef4444", hover_color="#b91c1c",
                                      width=90, state="disabled",
                                      command=self.stop_search)
        self.stop_btn.pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn, text="🗑  Clear", fg_color="gray40",
                      hover_color="gray30", width=90,
                      command=self.clear_all).pack(side="left")
        ctk.CTkButton(btn, text="📥  Export CSV", fg_color="#3b82f6",
                      hover_color="#1d4ed8", width=130,
                      command=self.export_to_csv).pack(side="right")
        ctk.CTkButton(btn, text="🗑  Clear Cache", fg_color="#7c3aed",
                      hover_color="#5b21b6", width=120,
                      command=self._clear_cache).pack(side="right", padx=8)

        # progress
        prog = ctk.CTkFrame(self, fg_color="transparent")
        prog.pack(fill="x", padx=16, pady=(0, 4))
        self.progress = ctk.CTkProgressBar(prog, height=12, corner_radius=6)
        self.progress.pack(fill="x", side="left", expand=True, padx=(0, 8))
        self.progress.set(0)
        self.pct_label = ctk.CTkLabel(prog, text="0%", width=40,
                                      font=ctk.CTkFont("Segoe UI", 12, "bold"))
        self.pct_label.pack(side="right")

        # status bar
        self.status_var = ctk.StringVar(value="Ready")
        ctk.CTkLabel(self, textvariable=self.status_var,
                     font=ctk.CTkFont("Segoe UI", 12), anchor="w",
                     fg_color=("gray85", "gray20"),
                     corner_radius=6).pack(fill="x", padx=16, pady=(0, 6))

        # ── Tabs ──
        self.tabs = ctk.CTkTabview(self, corner_radius=10)
        self.tabs.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        self.tabs.add("Results")
        self.tabs.add("History")
        self._build_results_tab()
        self._build_history_tab()

    # ── Results tab ───────────────────────────────────────────────────────────

    def _build_results_tab(self):
        tab = self.tabs.tab("Results")

        # filter bar
        fbar = ctk.CTkFrame(tab, fg_color="transparent")
        fbar.pack(fill="x", pady=(6, 4))
        ctk.CTkLabel(fbar, text="🔍 Filter:",
                     font=ctk.CTkFont("Segoe UI", 12)).pack(side="left")
        self.filter_var = ctk.StringVar()
        self.filter_var.trace_add("write", self._apply_filter)
        ctk.CTkEntry(fbar, textvariable=self.filter_var, width=280,
                     placeholder_text="PIN / district / state…").pack(
            side="left", padx=8)
        self.filter_col_var = ctk.StringVar(value="All Columns")
        ctk.CTkOptionMenu(fbar, variable=self.filter_col_var, width=160,
                          values=["All Columns", "PIN", "Post Office",
                                  "Branch Type", "District", "State", "Circle"],
                          command=lambda _: self._apply_filter()).pack(
            side="left", padx=4)
        ctk.CTkButton(fbar, text="✕", width=36, fg_color="gray40",
                      hover_color="gray30",
                      command=self._clear_filter).pack(side="left", padx=4)
        self.counter_var = ctk.StringVar(value="0 results")
        ctk.CTkLabel(fbar, textvariable=self.counter_var,
                     font=ctk.CTkFont("Segoe UI", 11)).pack(side="right", padx=8)

        # treeview style
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Custom.Treeview",
                        background="#1e1e2e", foreground="#cdd6f4",
                        fieldbackground="#1e1e2e", rowheight=26,
                        font=("Segoe UI", 11))
        style.configure("Custom.Treeview.Heading",
                        background="#313244", foreground="#89b4fa",
                        font=("Segoe UI", 11, "bold"))
        style.map("Custom.Treeview",
                  background=[("selected", "#45475a")],
                  foreground=[("selected", "#cdd6f4")])

        # wrapper frame uses grid internally — avoids pack/grid conflict with tab
        tree_frame = ctk.CTkFrame(tab, corner_radius=0, fg_color="transparent")
        tree_frame.pack(fill="both", expand=True)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        cols = ("PIN", "Post Office", "Branch Type", "District", "State", "Circle")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings",
                                 style="Custom.Treeview", selectmode="extended")
        widths = [80, 200, 110, 140, 140, 130]
        for col, w in zip(cols, widths):
            self.tree.heading(col, text=col,
                              command=lambda c=col: self._sort_column(c))
            self.tree.column(col, width=w, minwidth=60)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical",   command=self.tree.yview)
        hsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")

        self.tree.tag_configure("ok",       background="#1e2e1e")
        self.tree.tag_configure("cached",   background="#1e2030", foreground="#89dceb")
        self.tree.tag_configure("notfound", background="#2e1e1e", foreground="#f38ba8")
        self.tree.tag_configure("error",    background="#2e2a1e", foreground="#fab387")

    # ── History tab ───────────────────────────────────────────────────────────

    def _build_history_tab(self):
        tab = self.tabs.tab("History")
        hbar = ctk.CTkFrame(tab, fg_color="transparent")
        hbar.pack(fill="x", pady=(6, 4))
        ctk.CTkLabel(hbar, text="Past search runs",
                     font=ctk.CTkFont("Segoe UI", 13, "bold")).pack(side="left")
        ctk.CTkButton(hbar, text="🔄 Refresh", width=100,
                      command=self._refresh_history_tab).pack(side="right")
        ctk.CTkButton(hbar, text="🗑 Clear History", width=120,
                      fg_color="gray40", hover_color="gray30",
                      command=self._clear_history).pack(side="right", padx=8)

        style = ttk.Style()
        style.configure("History.Treeview",
                        background="#1e1e2e", foreground="#cdd6f4",
                        fieldbackground="#1e1e2e", rowheight=24,
                        font=("Segoe UI", 11))
        style.configure("History.Treeview.Heading",
                        background="#313244", foreground="#89b4fa",
                        font=("Segoe UI", 11, "bold"))
        style.map("History.Treeview",
                  background=[("selected", "#45475a")],
                  foreground=[("selected", "#cdd6f4")])

        hcols = ("Date/Time", "PINs Searched", "Cached", "Fetched",
                 "Records Found", "CSV File")
        self.htree = ttk.Treeview(tab, columns=hcols, show="headings",
                                  style="History.Treeview")
        hwidths = [160, 110, 80, 80, 120, 320]
        for col, w in zip(hcols, hwidths):
            self.htree.heading(col, text=col)
            self.htree.column(col, width=w, minwidth=50)

        hvsb = ttk.Scrollbar(tab, orient="vertical", command=self.htree.yview)
        self.htree.configure(yscrollcommand=hvsb.set)
        self.htree.pack(side="left", fill="both", expand=True)
        hvsb.pack(side="right", fill="y")

    def _refresh_history_tab(self):
        self.htree.delete(*self.htree.get_children())
        for rec in history_load():
            self.htree.insert("", "end", values=(
                rec.get("datetime", ""),
                rec.get("total",    ""),
                rec.get("cached",   ""),
                rec.get("fetched",  ""),
                rec.get("records",  ""),
                rec.get("csv",      "")
            ))

    def _clear_history(self):
        if messagebox.askyesno("Clear History", "Delete all history records?"):
            HISTORY_PATH.write_text("[]", encoding="utf-8")
            self._refresh_history_tab()

    # ══════════════════════════════════════════════════════════════════════════
    #  Helpers
    # ══════════════════════════════════════════════════════════════════════════

    def _on_slider(self, val):
        self.workers_label.configure(text=str(int(val)))

    def _toggle_theme(self):
        if ctk.get_appearance_mode() == "Dark":
            ctk.set_appearance_mode("light")
            self.theme_btn.configure(text="🌙  Dark")
        else:
            ctk.set_appearance_mode("dark")
            self.theme_btn.configure(text="☀  Light")

    def _get_pin_list(self):
        raw = self.pin_input.get("1.0", "end").replace(",", "\n")
        return list({p.strip() for p in raw.split("\n")
                     if p.strip() and p.strip().isdigit()
                     and len(p.strip()) == 6})

    def _clear_cache(self):
        if messagebox.askyesno("Clear Cache",
                               "Delete all cached PIN data?\n"
                               "Next search will re-fetch from API."):
            self._conn.execute("DELETE FROM pin_cache")
            self._conn.commit()
            self.status_var.set("Cache cleared.")

    def _apply_filter(self, *_):
        query   = self.filter_var.get().strip().lower()
        col     = self.filter_col_var.get()
        cols    = ["PIN", "Post Office", "Branch Type", "District", "State", "Circle"]
        col_idx = cols.index(col) if col in cols else None

        self.tree.delete(*self.tree.get_children())
        shown = 0
        for values, tag in self._all_rows:
            if query:
                if col_idx is not None:
                    match = query in str(values[col_idx]).lower()
                else:
                    match = any(query in str(v).lower() for v in values)
                if not match:
                    continue
            self.tree.insert("", "end", values=values, tags=(tag,))
            shown += 1
        self.counter_var.set(f"{shown:,} / {len(self._all_rows):,} results")

    def _clear_filter(self):
        self.filter_var.set("")

    def _sort_column(self, col):
        cols = ["PIN", "Post Office", "Branch Type", "District", "State", "Circle"]
        idx  = cols.index(col)
        rev  = self._sort_reverse.get(col, False)
        self._all_rows.sort(key=lambda r: str(r[0][idx]).lower(), reverse=rev)
        self._sort_reverse[col] = not rev
        self._apply_filter()

    # ══════════════════════════════════════════════════════════════════════════
    #  Core Search
    # ══════════════════════════════════════════════════════════════════════════

    def start_search(self):
        pins = self._get_pin_list()
        if not pins:
            messagebox.showwarning("No valid PINs",
                                   "Please enter 6-digit numeric PIN codes.")
            return

        self._stop_event.clear()
        self._running = True
        self.tree.delete(*self.tree.get_children())
        self._all_rows.clear()
        self.progress.set(0)
        self.pct_label.configure(text="0%")
        self.counter_var.set("0 results")
        self._total         = len(pins)
        self._done          = 0
        self._row_count     = 0
        self._cached_count  = 0
        self._fetched_count = 0
        self._search_start  = datetime.now()

        self.search_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        # ── cache lookup ──────────────────────────────────────────────────────
        cached_map    = {}
        pins_to_fetch = pins
        if self.use_cache_var.get():
            cached_map    = cache_lookup(self._conn, pins)
            pins_to_fetch = [p for p in pins if p not in cached_map]
            self._cached_count = len(cached_map)
            for pin, rows in cached_map.items():
                converted = [(r[0], r[1], r[2], r[3], r[4], r[5], "cached")
                             for r in rows]
                self._results_queue.put(converted)
                self._done += 1

        self.status_var.set(
            f"{self._cached_count:,} from cache  |  "
            f"{len(pins_to_fetch):,} to fetch  |  "
            f"{int(self.workers_var.get())} threads")

        if not pins_to_fetch:
            self._results_queue.put(None)
            return

        t = threading.Thread(target=self._worker_pool,
                             args=(pins_to_fetch,), daemon=True)
        t.start()

    def stop_search(self):
        self._stop_event.set()
        self.status_var.set("Stopping… please wait.")

    def _worker_pool(self, pins):
        workers        = int(self.workers_var.get())
        headers        = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                         "AppleWebKit/537.36 Chrome/120.0 Safari/537.36")}
        batch_to_cache = []

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(self._fetch_one, pin, headers): pin
                       for pin in pins}
            for future in as_completed(futures):
                if self._stop_event.is_set():
                    for f in futures:
                        f.cancel()
                    break
                rows = future.result()
                if rows:
                    batch_to_cache.extend(rows)
                    self._results_queue.put(rows)
                    self._fetched_count += 1
                    if len(batch_to_cache) >= 200:
                        cache_save(self._conn, batch_to_cache)
                        batch_to_cache.clear()

        if batch_to_cache:
            cache_save(self._conn, batch_to_cache)
        self._results_queue.put(None)

    def _fetch_one(self, pin, headers):
        for attempt in range(RETRY_LIMIT):
            if self._stop_event.is_set():
                return []
            try:
                r    = requests.get(
                    f"https://api.postalpincode.in/pincode/{pin}",
                    headers=headers, timeout=REQUEST_TIMEOUT)
                data = r.json()
                if data and data[0]["Status"] == "Success":
                    pos = data[0].get("PostOffice") or []
                    if pos:
                        return [(pin, po.get("Name",""), po.get("BranchType",""),
                                 po.get("District",""), po.get("State",""),
                                 po.get("Circle",""), "ok")
                                for po in pos]
                    return [(pin, "No Data", "-", "-", "-", "-", "notfound")]
                return [(pin, "NOT FOUND", "-", "-", "-", "-", "notfound")]
            except Exception:
                if attempt < RETRY_LIMIT - 1:
                    time.sleep(RETRY_DELAY)
        return [(pin, "Error", "Connection Failed", "-", "-", "-", "error")]

    # ── UI polling ────────────────────────────────────────────────────────────

    def _poll_results(self):
        batch = []
        try:
            while True:
                item = self._results_queue.get_nowait()
                if item is None:
                    self._on_search_done()
                    break
                batch.extend(item)
                self._done += 1
                if len(batch) >= BATCH_SIZE:
                    self._insert_rows(batch)
                    batch.clear()
        except Empty:
            pass
        if batch:
            self._insert_rows(batch)
        self.after(150, self._poll_results)

    def _insert_rows(self, rows):
        for row in rows:
            *values, tag = row
            self._all_rows.append((values, tag))
            self.tree.insert("", "end", values=values, tags=(tag,))
            self._row_count += 1

        pct = self._done / self._total if self._total else 0
        self.progress.set(pct)
        self.pct_label.configure(text=f"{int(pct*100)}%")
        self.counter_var.set(f"{self._row_count:,} results")
        self.status_var.set(
            f"Processed {self._done:,}/{self._total:,}  "
            f"({self._cached_count:,} cached · "
            f"{self._fetched_count:,} fetched · "
            f"{self._row_count:,} records)")

    def _on_search_done(self):
        self._running = False
        self.search_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        msg = "Stopped." if self._stop_event.is_set() else "Search completed ✓"
        self.status_var.set(
            f"{msg}  —  {self._row_count:,} records  "
            f"({self._cached_count:,} cached · {self._fetched_count:,} fetched)")
        self.progress.set(1.0)
        self.pct_label.configure(text="100%")

        csv_path = self._auto_save_csv()
        history_append({
            "datetime": self._search_start.strftime("%Y-%m-%d %H:%M:%S"),
            "total":    self._total,
            "cached":   self._cached_count,
            "fetched":  self._fetched_count,
            "records":  self._row_count,
            "csv":      str(csv_path) if csv_path else "—"
        })
        self._refresh_history_tab()

    def _auto_save_csv(self):
        if not self._all_rows:
            return None
        fname = DATA_DIR / f"search_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        try:
            with open(fname, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["PIN", "Post Office", "Branch Type",
                             "District", "State", "Circle"])
                for values, _ in self._all_rows:
                    w.writerow(values)
            self.status_var.set(
                self.status_var.get() + f"  |  Auto-saved → {fname.name}")
            return fname
        except Exception as e:
            print(f"Auto-save failed: {e}")
            return None

    # ── manual export ─────────────────────────────────────────────────────────

    def export_to_csv(self):
        if not self._all_rows:
            messagebox.showwarning("Nothing to export", "Run a search first.")
            return
        fp = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
            initialfile="pincode_results.csv",
            initialdir=str(DATA_DIR))
        if not fp:
            return
        with open(fp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["PIN", "Post Office", "Branch Type",
                         "District", "State", "Circle"])
            for values, _ in self._all_rows:
                w.writerow(values)
        self.status_var.set(f"Exported {len(self._all_rows):,} rows → {fp}")
        messagebox.showinfo("Done", f"Exported {len(self._all_rows):,} rows.")

    # ── clear ─────────────────────────────────────────────────────────────────

    def clear_all(self):
        self.tree.delete(*self.tree.get_children())
        self._all_rows.clear()
        self.pin_input.delete("1.0", "end")
        self.progress.set(0)
        self.pct_label.configure(text="0%")
        self.counter_var.set("0 results")
        self.status_var.set("Ready")
        self.filter_var.set("")


# ── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = PinFinderApp()
    app.mainloop()
