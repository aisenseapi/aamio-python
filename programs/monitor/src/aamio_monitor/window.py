"""Tk is optional and only imported on explicit desktop use."""
import time
import tkinter as tk
from tkinter import ttk

from .model import describe, media

INK = "#122741"
MUTED = "#496482"
TEAL = "#007469"
PAPER = "#f2f6fa"
WHITE = "#ffffff"
WARN = "#a94316"


class Dashboard:
    def __init__(self, root, history, interval):
        self.root = root
        self.history = history
        self.interval = interval
        self.sample = None
        self.job = None
        root.title("Aamio Monitor")
        root.minsize(840, 630)
        root.configure(bg=PAPER)
        top = tk.Frame(root, bg=INK, padx=22, pady=16)
        top.pack(fill="x")
        tk.Label(top, text="Aamio Monitor", font=("Segoe UI", 17, "bold"), fg=WHITE, bg=INK).pack(side="left")
        self.clock = tk.Label(top, fg="#c6ddf1", bg=INK)
        self.clock.pack(side="right")
        self.bell = tk.BooleanVar(value=False)
        body = tk.Frame(root, bg=PAPER, padx=22, pady=12)
        body.pack(fill="both", expand=True)
        self.health = tk.Label(body, anchor="w", justify="left", wraplength=770, bg=PAPER, fg=TEAL)
        self.health.pack(fill="x", pady=(0, 10))
        style = ttk.Style()
        style.configure("Nodes.Treeview", rowheight=27)
        self.nodes = self.table(body, ["Local label", "Source", "Observation", "Waiting", "Sample time"], 6)
        self.nodes.tag_configure("alert", foreground=WARN)
        self.nodes.tag_configure("ok", foreground=TEAL)
        self.nodes.bind("<<TreeviewSelect>>", self.detail)
        self.info = tk.Label(body, text="", fg=INK, bg=PAPER, wraplength=770, justify="left", anchor="w")
        self.info.pack(fill="x", pady=(12, 7))
        self.chart = tk.Canvas(body, height=112, bg=WHITE, highlightthickness=0)
        self.chart.pack(fill="x")
        self.chart.bind("<Configure>", self.detail)
        tk.Label(body, fg=MUTED, bg=PAPER, text="Returned transport sends in this owner session   ·   Mean time to confirmation").pack(anchor="w", pady=(10, 5))
        self.links = self.table(body, ["Medium", "Total", "Confirmed", "Unknown", "Queued", "Handoff", "Bytes", "Mean"], 4)
        ttk.Checkbutton(body, text="Sound on new alerts", variable=self.bell).pack(anchor="w", pady=(8, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)

    def table(self, parent, labels, n):
        panel = ttk.Frame(parent)
        panel.pack(fill="both", expand=True)
        cols = ["col%d" % i for i in range(len(labels))]
        tree = ttk.Treeview(panel, show="headings", columns=cols, height=n, selectmode="browse", style="Nodes.Treeview")
        for col, label in zip(cols, labels):
            tree.heading(col, text=label, anchor="w")
            tree.column(col, width=92, anchor="w")
        bar = ttk.Scrollbar(panel, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    def refresh(self):
        """One reading, and the next one asked for whatever this one did.

        A reading that raised left no timer behind, and the window kept its last picture, green included, for good
        (a review of 14 December 2026). Now it says that the picture is old and tries again.
        """
        try:
            self.show(self.history.poll())
        except Exception as error:
            self.health.configure(text="Reading failed (%s). The picture below is old." % type(error).__name__, fg=WARN)
            for label in self.nodes.get_children():
                self.nodes.item(label, tags=("alert",))
        finally:
            self.job = self.root.after(self.interval * 1000, self.refresh)

    def show(self, sample):
        self.sample = sample
        self.clock.configure(text=f'Local observations    /    {time.strftime("%H:%M:%S")}')
        problems = sample["alerts"]
        summary = "    ·    ".join(problems[:3])
        if len(problems) > 3:
            summary += f"    +{len(problems) - 3} more"
        quiet = "No active alerts in what the selected sources observe"
        if any(kind == "home" for kind, _ in self.history.inputs.values()):
            # The status has no member for the inbox: say so where the window would otherwise look all clear.
            quiet += ". The status does not show whether an inbox is read."
        self.health.configure(text=summary or quiet, fg=WARN if problems else TEAL)
        if sample["new_alerts"] and self.bell.get():
            self.root.bell()
        for label, row in sample["nodes"].items():
            when = row.get("observed_at")
            t = time.strftime("%H:%M:%S", time.localtime(when)) if when else "—"
            if "recorded_at" in row:
                t = time.strftime("%d %b %H:%M:%S", time.localtime(row["recorded_at"]))
            waiting = self.history.values[label][-1] if self.history.values[label] else None
            status = ("Last: " if "recorded_at" in row else "") + row["state"]
            if row.get("restarts"):
                status += f' (replaced {row["restarts"]}x)'
            values = [label, row["kind"], status, "—" if waiting is None else waiting, t]
            tag = "alert" if any(p.startswith(label + ":") for p in problems) else "ok"
            if self.nodes.exists(label):
                self.nodes.item(label, values=values, tags=(tag,))
            else:
                self.nodes.insert("", "end", iid=label, values=values, tags=(tag,))
        if not self.nodes.selection():
            self.nodes.selection_set(self.nodes.get_children()[0])
        self.detail()

    def detail(self, event=None):
        if not self.sample or not self.nodes.selection():
            return
        name = self.nodes.selection()[0]
        row = self.sample["nodes"][name]
        self.info.configure(text=name + "    /    " + describe(row))
        self.links.delete(*self.links.get_children())
        for series in media(row):
            self.links.insert("", "end", values=series)
        graph = self.chart
        graph.delete("all")
        w = max(100, graph.winfo_width())
        if "recorded_at" in row:
            graph.create_text(14, 16, text="Last recorded CLI result only. Queue and live health are unavailable.",
                              anchor="w", fill=MUTED)
            return
        series = list(self.history.values[name])
        peak = max([1, *[n for n in series if n is not None]])
        graph.create_text(14, 16, text=f"Waiting   /   last {len(series)} readings   /   {self.interval} s interval   /   gaps mean unavailable",
                          anchor="w", fill=MUTED)
        graph.create_line(40, 96, w - 12, 96, fill="#cbd9e4")
        graph.create_text(14, 39, text=str(peak), anchor="w", fill=MUTED)
        last = None
        for i, n in enumerate(series):
            if n is None:
                last = None
                continue
            x, y = 40 + i * (w - 54) / max(12, len(series) - 1), 96 - 56 * n / peak
            if last:
                graph.create_line(*last, x, y, fill=TEAL, width=2)
            graph.create_oval(x - 2, y - 2, x + 2, y + 2, fill=TEAL, outline="")
            last = x, y

    def close(self):
        if self.job is not None:
            self.root.after_cancel(self.job)
        self.root.destroy()


def run(history, interval):
    try:
        root = tk.Tk()
    except tk.TclError:
        raise RuntimeError("No local display") from None
    dashboard = Dashboard(root, history, interval)
    dashboard.refresh()
    root.mainloop()
