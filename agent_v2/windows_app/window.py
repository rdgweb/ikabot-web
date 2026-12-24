"""The window: the agents of this computer, each linked to its node — add, switch on and off, remove."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import tkinter as tk
import webbrowser
from urllib.parse import urlsplit

from PIL import ImageTk

from . import link, paint, place, processes, setup
from .paint import AMBER, BLUE, BLUE_OVER, CARD, DARK, GREEN, INK, LINE, MUTED, RED, SOFT

WIDTH, HEIGHT, TOP = 440, 476, 92
ROWS, ROW = 5, 62
STATES = {"online": ("Conectado", GREEN, "check-lg"), "connecting": ("Conectando", AMBER, "hourglass-split"),
          "offline": ("Sem contato com o hub", RED, "wifi-off"), "refused": ("Chave recusada", RED, "key"),
          "unlinked": ("Sem código", RED, "key"), "stopped": ("Desligado", MUTED, "power")}
HINTS = {"offline": "Volta sozinho quando a conexão voltar", "refused": "Gere outro código na página do nó",
         "unlinked": "Gere outro código na página do nó", "stopped": "Não executa jobs"}


def current_state(agent) -> str:
    if not processes.running(agent):
        return "stopped"
    state = place.read(agent.state).get("state")
    return state if state in STATES else "connecting"


def sharp() -> None:
    """Real pixels instead of an enlarged picture on high resolution screens."""
    for library, function, value in (("shcore", "SetProcessDpiAwareness", 1), ("user32", "SetProcessDPIAware", None)):
        try:
            call = getattr(ctypes.WinDLL(library), function)
            call(value) if value is not None else call()
            return
        except (OSError, AttributeError):
            continue


class Window:
    def __init__(self, code: str = "", scene: str = ""):
        sharp()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("IkaHub Agente")
        self.root.resizable(False, False)
        if getattr(sys, "frozen", False):
            self.root.iconbitmap(default=sys.executable)
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
        self.canvas = tk.Canvas(self.root, width=round(WIDTH * self.scale), height=round(HEIGHT * self.scale), highlightthickness=0, bd=0,
                                takefocus=1)
        self.canvas.pack()
        self.entry = tk.Text(self.root, font=("Consolas", -round(12 * self.scale)), bg=DARK, fg="#b9e3a6", insertbackground="#ffffff", relief="flat",
                             bd=0, highlightthickness=0, wrap="char", undo=True, selectbackground="#4a4636")
        self.entry.insert("1.0", code)
        self.entry.bind("<<Modified>>", self.typed)
        self.entry.bind("<Tab>", lambda event: self.canvas.focus_set() or "break")
        self.zones: list = []
        self.over = self.held = None
        self.chosen = -1                                     # the button reached with Tab
        self.notice, self.angle, self.result = "", 0, 0
        self.agents, self.agent, self.skip, self.names = place.agents(), None, 0, {}
        for event, action in (("<Motion>", self.moved), ("<Leave>", self.moved), ("<Button-1>", self.pressed), ("<ButtonRelease-1>", self.released),
                              ("<Tab>", self.next), ("<Shift-Tab>", lambda e: self.next(e, -1)), ("<Return>", self.use), ("<space>", self.use),
                              ("<MouseWheel>", self.wheel)):
            self.canvas.bind(event, action)
        self.root.bind("<FocusIn>", lambda event: self.offer_clipboard())
        self.scene = ""
        if not scene and place.installed():
            setup.begin_all()
        self.go("code") if code and not scene else self.go(scene) if scene else self.home()
        self.root.update_idletasks()
        x, y = (self.root.winfo_screenwidth() - self.canvas.winfo_reqwidth()) // 2, (self.root.winfo_screenheight() - self.canvas.winfo_reqheight()) // 3
        self.root.geometry(f"+{x}+{y}")
        self.root.deiconify()
        self.dark_bar()

    def dark_bar(self) -> None:
        """Windows' own title bar in the color of the brand strip (Windows 11); dark on Windows 10."""
        try:
            handle = ctypes.windll.user32.GetParent(self.root.winfo_id())
            r, g, b = paint.rgb(paint.TOP)
            for attribute, value in ((20, 1), (35, r | g << 8 | b << 16)):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, attribute, ctypes.byref(ctypes.c_int(value)), 4)
        except (OSError, AttributeError):
            pass

    # ---- drawing

    def home(self) -> None:
        """One agent: its own page. More: the list."""
        self.agents = place.agents() if place.installed() else []
        self.agent = self.agents[0] if len(self.agents) == 1 else None
        self.go("state" if self.agent else "list" if self.agents else "code")

    def show(self, agent) -> None:
        self.agent = agent
        self.go("state")

    def name(self, agent) -> str:
        """The node's name on the hub; until it connects, the one that came in the code."""
        known = place.read(agent.state).get("node")
        if known:
            self.names[agent.id] = known
        elif agent.id not in self.names:
            try:
                self.names[agent.id] = link.load(agent).get("name")
            except (link.LinkError, ValueError):
                self.names[agent.id] = ""
        return self.names[agent.id] or "Agente"

    def go(self, scene: str) -> None:
        self.scene, self.over, self.chosen = scene, None, -1
        self.draw()
        if scene == "code":
            self.entry.focus_set()
            self.offer_clipboard()
        else:
            self.canvas.focus_set()
        self.tick(scene)

    def tick(self, scene: str) -> None:
        """The state is read again every second and a half; the waiting circle turns."""
        if scene != self.scene or not self.root.winfo_exists():
            return
        if scene == "working":
            self.angle = (self.angle + 18) % 360
            self.draw()
            self.root.after(45, lambda: self.tick(scene))
        elif scene in ("state", "list"):
            self.draw()
            self.root.after(1500, lambda: self.tick(scene))

    def draw(self) -> None:
        sheet = paint.Sheet(WIDTH, HEIGHT, self.scale)
        sheet.top(TOP, place.version())
        self.zones, self.sheet = [], sheet
        self.canvas.delete("all")
        getattr(self, "draw_" + self.scene)(sheet)
        self.picture = ImageTk.PhotoImage(sheet.image)
        self.canvas.create_image(0, 0, image=self.picture, anchor="nw")
        if self.scene == "code":
            px = sheet.px
            self.canvas.create_window(px(40), px(180), window=self.entry, width=px(WIDTH - 80), height=px(78), anchor="nw")

    def button(self, x, y, w, h, text, icon, command, kind="ghost", enabled=True) -> None:
        at = len(self.zones)
        over = enabled and self.over == at
        fill, line, color = {"main": (BLUE_OVER if over else BLUE, None, "#ffffff"), "danger": ("#9c3425" if over else RED, None, "#ffffff"),
                             "ghost": ("#f7efde" if over else CARD, LINE, INK), "remove": (SOFT[RED] if over else CARD, LINE, RED),
                             "dark": ("#46412f" if over else "#343024", None, "#e9dcc0")}[kind]
        if not enabled:
            fill, line, color = "#e2d9c6", None, "#a39a86"
        if enabled and self.chosen == at:
            self.sheet.box(x - 3, y - 3, w + 6, h + 6, "#f1e8d6", BLUE, 14, 1.6)
        self.sheet.box(x, y, w, h, fill, line, 11)
        size = 14 if h >= 42 else 12.5
        wide = self.sheet.length(text, "semibold", size)
        gap = (size + 11 if icon else 0)
        start = x + (w - wide - gap) / 2
        if icon:
            self.sheet.icon(start + size / 2, y + h / 2, icon, size + 4, color)
        self.sheet.text(start + gap, y + h / 2 - .5, text, "semibold", size, color)
        self.zones.append(((x, y, x + w, y + h), command if enabled else None))

    def circle(self, x, y, size, icon, color) -> None:
        self.sheet.box(x - size / 2, y - size / 2, size, size, SOFT[color], None, size / 2)
        self.sheet.icon(x, y, icon, size * .52, color)

    def draw_code(self, s) -> None:
        s.text(24, 126, "Adicionar agente" if self.agents else "Ligar este computador", "bold", 19)
        s.box(24, 152, WIDTH - 48, 154, CARD, LINE, 16)
        s.box(34, 170, WIDTH - 68, 98, DARK, None, 11)
        code, good = self.code(), None
        if code:
            try:
                good = link.parse(code)
            except link.LinkError as exc:
                self.notice = self.notice or str(exc)
        again = bool(good) and good["node"] in [agent.id for agent in self.agents]
        if good:
            name = " · ".join(filter(None, (good["name"], urlsplit(good["hub"]).hostname)))
            s.icon(44, 287, "check-lg", 17, GREEN)
            s.text(58, 286, name, "semibold", 12.5, GREEN, limit=WIDTH - 110)
        elif self.notice:
            s.text(38, 286, self.notice, size=12, color=RED, limit=WIDTH - 76)
        else:
            s.text(38, 286, "Na página do nó: Instalar > Windows", size=12, color=MUTED)
        self.button(24, 330, WIDTH - 48, 46, "Trocar a chave" if again else "Adicionar agente" if self.agents else "Instalar",
                    "key" if again else "plus-lg" if self.agents else "download", self.install, "main", bool(good))
        if self.agents:
            half = (WIDTH - 60) / 2
            self.button(24, 390, half, 40, "Voltar", "arrow-left", self.leave_code)
            self.button(36 + half, 390, half, 40, "Colar", "clipboard", self.paste)
        else:
            self.button(24, 390, WIDTH - 48, 40, "Colar código", "clipboard", self.paste)

    def draw_working(self, s) -> None:
        s.turning(WIDTH / 2, 222, 62, self.angle)
        s.text(WIDTH / 2, 288, self.doing, "bold", 18, anchor="mm")

    def draw_list(self, s) -> None:
        states = [current_state(agent) for agent in self.agents]
        s.text(24, 120, "Agentes", "bold", 19)
        s.text(24, 141, f"{states.count('online')} de {len(states)} conectados", size=12, color=MUTED)
        self.button(WIDTH - 24 - 116, 110, 116, 36, "Adicionar", "plus-lg", lambda: self.go("code"), "main")
        self.skip = max(0, min(self.skip, len(self.agents) - ROWS))
        wide = WIDTH - 48 - (12 if len(self.agents) > ROWS else 0)
        for at, (agent, state) in enumerate(list(zip(self.agents, states))[self.skip:self.skip + ROWS]):
            y, (text, color, icon) = 160 + at * ROW, STATES[state]
            over = self.over == len(self.zones)
            if self.chosen == len(self.zones):
                s.box(21, y - 3, wide + 6, ROW, "#f1e8d6", BLUE, 17, 1.6)
            s.box(24, y, wide, ROW - 6, "#f7efde" if over else CARD, LINE, 14)
            self.circle(53, y + 28, 36, icon, color)
            s.text(82, y + 19, self.name(agent), "semibold", 14, limit=wide - 150)
            s.text(82, y + 38, text, size=12, color=color, limit=wide - 150)
            s.text(wide - 14, y + 28, f"v{agent.version()}", size=11.5, color=MUTED, anchor="rm")
            s.icon(wide + 6, y + 28, "chevron-right", 14, "#b9ab8e")
            self.zones.append(((24, y, 24 + wide, y + ROW - 6), lambda agent=agent: self.show(agent)))
        if len(self.agents) > ROWS:
            tall = ROWS * ROW - 6
            s.box(WIDTH - 29, 160, 5, tall, "#e2d5ba", None, 2.5)
            s.box(WIDTH - 29, 160 + tall * self.skip / len(self.agents), 5, tall * ROWS / len(self.agents), "#b5832f", None, 2.5)

    def draw_state(self, s) -> None:
        agent, state = self.agent, current_state(self.agent)
        text, color, icon = STATES[state]
        s.box(24, 112, WIDTH - 48, 104, CARD, LINE, 18)
        self.circle(76, 164, 60, icon, color)
        up = 0 if state == "online" else 10
        s.text(122, 152 - up, self.name(agent), "semibold", 13, MUTED, limit=WIDTH - 160)
        s.text(122, 174 - up, text, "bold", 19, limit=WIDTH - 160)
        if state != "online":
            s.text(122, 187, HINTS.get(state, "Aguarde um instante"), size=12, color=MUTED, limit=WIDTH - 160)
        half = (WIDTH - 60) / 2
        for x, name, title, value in ((24, "tag", "Versão", agent.version()),
                                      (36 + half, "windows", "Início", "Manual" if agent.off.exists() else "Com o Windows")):
            s.box(x, 228, half, 62, CARD, LINE, 14)
            s.icon(x + 27, 259, name, 24, "#b5832f")
            s.text(x + 50, 249, title, size=11.5, color=MUTED)
            s.text(x + 50, 268, value, "semibold", 13.5)
        self.button(24, 308, WIDTH - 48, 46, "Abrir no hub", "box-arrow-up-right", self.open_hub, "main")
        if state in ("refused", "unlinked"):
            self.button(24, 366, half, 40, "Novo código", "key", lambda: self.go("code"))
        else:
            off = state == "stopped"
            self.button(24, 366, half, 40, "Ligar" if off else "Desligar", "play-fill" if off else "power", lambda: self.switch(off))
        self.button(36 + half, 366, half, 40, "Registro", "file-text", self.open_log)
        if len(self.agents) > 1:
            self.button(24, 416, half, 40, "Todos os agentes", "arrow-left", self.home)
        else:
            self.button(24, 416, half, 40, "Adicionar agente", "plus-lg", lambda: self.go("code"))
        self.button(36 + half, 416, half, 40, "Remover", "trash", lambda: self.go("confirm"), "remove")

    def draw_confirm(self, s) -> None:
        self.circle(WIDTH / 2, 164, 68, "trash", RED)
        whole = self.agent is None or len(self.agents) < 2
        title = (f"Remover os {len(self.agents)} agentes?" if len(self.agents) > 1 else "Remover o agente?") if whole else f"Remover {self.name(self.agent)}?"
        while s.length(title, "bold", 20) > WIDTH - 60:
            title = title.rstrip("…?")[:-1].rstrip() + "…?"
        s.text(WIDTH / 2, 228, title, "bold", 20, anchor="mm")
        s.text(WIDTH / 2, 258, "O nó e as contas continuam no hub.", size=13.5, color=MUTED, anchor="mm")
        self.button(24, 312, WIDTH - 48, 46, "Remover deste computador", "trash", self.remove if whole else self.forget, "danger")
        self.button(24, 372, WIDTH - 48, 40, "Cancelar", "", self.cancel)

    def draw_removed(self, s) -> None:
        self.circle(WIDTH / 2, 164, 68, "check-lg", GREEN)
        s.text(WIDTH / 2, 228, "Agente removido", "bold", 20, anchor="mm")
        if self.notice:
            s.text(WIDTH / 2, 258, self.notice, size=12.5, color=MUTED, anchor="mm")
        self.button(24, 312, WIDTH - 48, 46, "Fechar", "", self.root.destroy, "main")

    # ---- mouse and keyboard

    def at(self, event) -> int | None:
        x, y = event.x / self.scale, event.y / self.scale
        return next((i for i, ((a, b, c, d), command) in enumerate(self.zones) if command and a <= x <= c and b <= y <= d), None)

    def moved(self, event) -> None:
        over = self.at(event)
        if over != self.over:
            self.over = over
            self.canvas.config(cursor="hand2" if over is not None else "")
            self.draw()

    def pressed(self, event) -> None:
        self.held = self.at(event)

    def released(self, event) -> None:
        at, held, self.held = self.at(event), self.held, None
        if at is not None and at == held:
            self.zones[at][1]()

    def next(self, event, step: int = 1) -> str:
        able = [i for i, (_, command) in enumerate(self.zones) if command]
        if able:
            last = self.chosen
            self.chosen = able[(able.index(last) + step) % len(able)] if last in able else able[0 if step > 0 else -1]
            if self.scene == "code" and last in able and self.chosen == able[0 if step > 0 else -1]:
                self.chosen = -1
                self.entry.focus_set()
            self.draw()
        return "break"

    def use(self, event) -> str:
        if 0 <= self.chosen < len(self.zones) and self.zones[self.chosen][1]:
            self.zones[self.chosen][1]()
        return "break"

    def wheel(self, event) -> None:
        if self.scene == "list":
            self.skip -= 1 if event.delta > 0 else -1
            self.draw()

    # ---- the code

    def code(self) -> str:
        return "".join(self.entry.get("1.0", "end").split())

    def typed(self, event) -> None:
        if self.entry.edit_modified():
            self.entry.edit_modified(False)
            self.notice = ""
            if self.scene == "code":
                self.draw()

    def write(self, text: str) -> None:
        self.entry.delete("1.0", "end")
        self.entry.insert("1.0", text)

    def clipboard(self) -> str:
        try:
            return self.root.clipboard_get().strip()
        except tk.TclError:
            return ""

    def offer_clipboard(self) -> None:
        """The code was just copied on the hub: it is already in the field when the window comes to the front."""
        if self.scene != "code" or self.code():
            return
        text = self.clipboard()
        try:
            link.parse(text)
        except link.LinkError:
            return
        self.write(text)

    def paste(self) -> None:
        text = self.clipboard()
        if text:
            self.write(text[:4000])

    def leave_code(self) -> None:
        self.write("")
        self.home()

    # ---- actions

    def do(self, doing: str, action, done, failed) -> None:
        """Off the window's thread, so it never looks frozen."""
        self.doing, result = doing, {}
        self.go("working")

        def work():
            try:
                result["value"] = action()
            except Exception as exc:  # noqa: BLE001 - shown to the person
                result["error"] = exc
            result["done"] = True

        def look():
            if not result.get("done"):
                self.root.after(120, look)
            elif "error" in result:
                failed(result["error"])
            else:
                done(result["value"])

        threading.Thread(target=work, daemon=True).start()
        look()

    def install(self) -> None:
        code = self.code()

        def failed(exc):
            self.notice = str(exc) if isinstance(exc, link.LinkError) else "Não foi possível instalar neste computador."
            self.go("code")

        self.do("Adicionando…" if self.agents else "Instalando…", lambda: setup.install(code), lambda value: self.leave_code(), failed)

    def switch(self, on: bool) -> None:
        back = lambda *_: self.go("state")  # noqa: E731
        self.do("Ligando…" if on else "Desligando…", lambda: setup.switch(self.agent, on), back, back)

    def forget(self) -> None:
        self.do("Removendo…", lambda: setup.forget(self.agent), lambda _: self.home(), lambda _: self.home())

    def open_log(self) -> None:
        self.agent.logs.mkdir(parents=True, exist_ok=True)
        os.startfile(self.agent.logs)

    def open_hub(self) -> None:
        try:
            chosen = link.load(self.agent)
        except link.LinkError:
            return
        webbrowser.open(f"{chosen['hub']}/accounts/nodes/{chosen['node']}/")

    def cancel(self) -> None:
        self.go("state") if self.agent else self.root.destroy()

    def remove(self) -> None:
        setup.uninstall_from_outside(quiet=False)
        self.root.destroy()

    def erase(self) -> None:
        """In the temporary copy: the window that asked for it is closing."""
        def action():
            time.sleep(1)
            return setup.uninstall()

        def done(clean):
            self.result = 0 if clean else 1
            self.notice = "" if clean else "Alguns arquivos estão em uso; apague-os depois de reiniciar."
            self.go("removed")

        self.do("Removendo…", action, done, lambda exc: done(False))

    def run(self) -> int:
        self.root.mainloop()
        return self.result


def main(command: str, code: str = "") -> int:
    if command == "uninstall":
        return Window(scene="confirm").run()
    if command == "remove":
        window = Window(scene="removed")
        window.erase()
        return window.run()
    return Window(code).run()
