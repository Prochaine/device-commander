"""Dialogy a pomocné widgety ve stylu Midnight Commanderu."""

from __future__ import annotations

import ipaddress
from typing import Optional

from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import DataTable as DataTableBase
from textual.widgets import Button, Input, Label, OptionList, RadioButton, RadioSet, Static
from textual.widgets.option_list import Option


class FKey(Static):
    """Jedna položka spodní lišty funkčních kláves (klikací)."""

    def __init__(self, num: int, label: str, action: str) -> None:
        super().__init__(classes="fkey")
        self.num = num
        self.label = label
        self.action = action

    def render(self) -> Text:
        return Text.assemble((f"{self.num}", "bold #ffffff on #000000"), (self.label, ""))

    async def on_click(self) -> None:
        if self.action:
            await self.app.run_action(self.action)


class FKeyBar(Horizontal):
    # Rozložení jako v běžných programech: F2 přejmenovat, F3 hledat, F5 aktualizace, F7 nový, F8 smazat…
    KEYS = [
        (1, "Pomoc", "help"),
        (2, "Přejm", "rename"),
        (3, "Hledat", "scan"),
        (4, "Filtr", "filter_kind"),
        (5, "Aktual", "update_fw"),
        (6, "Obnov", "refresh"),
        (7, "Přidat", "add"),
        (8, "Odebr", "remove"),
        (9, "Menu", "menu"),
        (10, "Konec", "quit"),
    ]

    def compose(self) -> ComposeResult:
        for num, label, action in self.KEYS:
            yield FKey(num, label, action)


# Šipky v dialozích: přechod mezi poli a tlačítky (jako Tab). Prvky, které šipky používají samy
# (textové pole ←/→, seznamy ↑/↓), je dostanou dřív - na kraji seznamu se pak přejde dál.
ARROWS = [
    Binding("down,right", "app.focus_next", show=False),
    Binding("up,left", "app.focus_previous", show=False),
]


class EdgeRadioSet(RadioSet):
    """RadioSet, ze kterého se šipkou na prvním / posledním přepínači přejde na předchozí / další pole."""

    def action_next_button(self) -> None:
        if self._selected is not None and self._selected >= len(self._nodes) - 1:
            self.screen.focus_next()
        else:
            super().action_next_button()

    def action_previous_button(self) -> None:
        if not self._selected:
            self.screen.focus_previous()
        else:
            super().action_previous_button()


def _edge_list(base):  # noqa: ANN001, ANN202 - OptionList / SelectionList s přechodem na kraji
    class Edge(base):
        def action_cursor_down(self) -> None:
            if self.highlighted is not None and self.highlighted >= self.option_count - 1:
                self.screen.focus_next()
            else:
                super().action_cursor_down()

        def action_cursor_up(self) -> None:
            if not self.highlighted:
                self.screen.focus_previous()
            else:
                super().action_cursor_up()

    Edge.__name__ = base.__name__
    return Edge


class ConfirmDialog(ModalScreen[bool]):
    BINDINGS = [
        Binding("escape,n", "answer(False)", show=False),
        Binding("y,a", "answer(True)", show=False),
        *ARROWS,
    ]

    def __init__(self, title: str, message: str) -> None:
        super().__init__()
        self._title = title
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as v:
            v.border_title = f" {self._title} "
            yield Static(self._message, classes="msg")
            with Horizontal(classes="buttons"):
                yield Button(Text("[ Ano ]"), id="yes")
                yield Button(Text("[ Ne ]"), id="no")

    def on_mount(self) -> None:
        self.query_one("#yes", Button).focus()

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class InputDialog(ModalScreen[Optional[str]]):
    BINDINGS = [Binding("escape", "cancel", show=False), *ARROWS]

    def __init__(self, title: str, label: str, value: str = "", password: bool = False, placeholder: str = "") -> None:
        super().__init__()
        self._title = title
        self._label = label
        self._value = value
        self._password = password
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as v:
            v.border_title = f" {self._title} "
            yield Label(self._label)
            yield Input(value=self._value, password=self._password, placeholder=self._placeholder, id="value")
            with Horizontal(classes="buttons"):
                yield Button(Text("[ OK ]"), id="ok")
                yield Button(Text("[ Zrušit ]"), id="cancel")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self.query_one(Input).value if event.button.id == "ok" else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CredentialsDialog(ModalScreen[Optional[tuple[str, str]]]):
    """Přihlašovací jméno a heslo k zařízení."""

    BINDINGS = [Binding("escape", "cancel", show=False), *ARROWS]

    def __init__(self, title: str, message: str, user: str = "admin") -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._user = user

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as v:
            v.border_title = f" {self._title} "
            yield Static(self._message, classes="msg")
            with Horizontal(classes="row"):
                yield Label("Uživatel:")
                yield Input(value=self._user, id="user")
            with Horizontal(classes="row"):
                yield Label("Heslo:")
                yield Input(password=True, id="password")
            with Horizontal(classes="buttons"):
                yield Button(Text("[ OK ]"), id="ok")
                yield Button(Text("[ Zrušit ]"), id="cancel")

    def on_mount(self) -> None:
        self.query_one("#password" if self._user else "#user", Input).focus()

    def _submit(self) -> None:
        self.dismiss((self.query_one("#user", Input).value.strip(), self.query_one("#password", Input).value))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "user":
            self.query_one("#password", Input).focus()
        else:
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self._submit()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TextViewer(ModalScreen[None]):
    """Prohlížeč textu/JSONu (jako F3 v MC)."""

    BINDINGS = [
        Binding("escape,q,f3,f10", "close", show=False),
    ]

    def __init__(self, title: str, content: str, language: Optional[str] = "json") -> None:
        super().__init__()
        self._title = title
        self._content = content
        self._language = language

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="viewer") as v:
            v.border_title = f" {self._title} "
            v.border_subtitle = " Esc = zavřít "
            if self._language:
                yield Static(
                    Syntax(self._content, self._language, theme="native", background_color="#000080", word_wrap=True)
                )
            else:
                yield Static(Text.from_markup(self._content))

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


class NetworkDialog(ModalScreen[Optional[dict]]):
    """Nastavení IPv4: DHCP nebo statická adresa."""

    BINDINGS = [Binding("escape", "cancel", show=False), *ARROWS]
    FIELDS = [("ip", "IP adresa:"), ("netmask", "Maska:"), ("gw", "Brána:"), ("dns", "DNS:")]

    def __init__(self, title: str, iface: str, mode: str, values: dict[str, str]) -> None:
        super().__init__()
        self._title = title
        self._iface = iface
        self._mode = mode
        self._values = values

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as v:
            v.border_title = f" {self._title} "
            yield Static(f"Rozhraní: {self._iface}", classes="msg")
            with EdgeRadioSet(id="mode"):
                yield RadioButton("DHCP (automaticky)", value=self._mode != "static", id="dhcp")
                yield RadioButton("Statická IP", value=self._mode == "static", id="static")
            for key, label in self.FIELDS:
                with Horizontal(classes="row"):
                    yield Label(label)
                    yield Input(value=self._values.get(key) or "", id=key)
            yield Static("", id="err")
            with Horizontal(classes="buttons"):
                yield Button(Text("[ OK ]"), id="ok")
                yield Button(Text("[ Zrušit ]"), id="cancel")

    def on_mount(self) -> None:
        self._sync()
        self.query_one(RadioSet).focus()

    def _static(self) -> bool:
        return self.query_one("#static", RadioButton).value

    def _sync(self) -> None:
        for key, _ in self.FIELDS:
            self.query_one(f"#{key}", Input).disabled = not self._static()

    def on_radio_set_changed(self) -> None:
        self._sync()

    def _submit(self) -> None:
        if not self._static():
            self.dismiss({"mode": "dhcp"})
            return
        vals = {k: self.query_one(f"#{k}", Input).value.strip() for k, _ in self.FIELDS}
        err = self.query_one("#err", Static)
        try:
            ip = ipaddress.IPv4Address(vals["ip"])
            net = ipaddress.IPv4Network(f"{ip}/{vals['netmask']}", strict=False)
            if vals["gw"]:
                gw = ipaddress.IPv4Address(vals["gw"])
                if gw not in net:
                    raise ValueError(f"brána {gw} není v síti {net}")
            if vals["dns"]:
                ipaddress.IPv4Address(vals["dns"])
            if ip in (net.network_address, net.broadcast_address):
                raise ValueError(f"{ip} je adresa sítě nebo broadcast")
        except ValueError as e:
            err.update(Text(f"Chyba: {e}", style="bold #aa0000"))
            return
        vals["netmask"] = str(net.netmask)
        self.dismiss({"mode": "static", **vals})

    def on_input_submitted(self) -> None:
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self._submit()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class MenuDialog(ModalScreen[Optional[str]]):
    """Nabídka akcí (F9) - šipky + Enter, Esc zavře. Vrací název akce."""

    BINDINGS = [Binding("escape,f9,f10", "cancel", show=False)]

    def __init__(self, title: str, items: list[Optional[tuple[str, str, str, bool]]]) -> None:
        """items: (popis, klávesa, akce, povoleno) nebo None jako oddělovač."""
        super().__init__()
        self._title = title
        self._items = items

    def compose(self) -> ComposeResult:
        width = max(len(i[0]) for i in self._items if i) + 4
        opts: list[Optional[Option]] = []
        self._actions: dict[str, str] = {}  # id položky -> akce (stejná akce může být v menu víckrát)
        for it in self._items:
            if it is None:
                opts.append(None)
                continue
            label, key, action, enabled = it
            prompt = Text(label.ljust(width))
            prompt.append(key.rjust(10))
            oid = f"opt{len(self._actions)}"
            self._actions[oid] = action
            opts.append(Option(prompt, id=oid, disabled=not enabled))
        with Vertical(classes="menu") as v:
            v.border_title = f" {self._title} "
            yield OptionList(*opts, markup=False)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self._actions.get(event.option.id or ""))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ClickTable(DataTableBase):
    """DataTable, která po kliknutí myší na řádek pošle RowClicked (DataTable kliknutí dál nepředává)."""

    class RowClicked(Message):
        def __init__(self, table: "ClickTable", row: int) -> None:
            super().__init__()
            self.table = table
            self.row = row

        @property
        def control(self) -> "ClickTable":
            return self.table

    async def _on_click(self, event) -> None:  # noqa: ANN001
        await super()._on_click(event)
        row = event.style.meta.get("row", -1) if event.style else -1
        if row >= 0:  # řádek, ne záhlaví
            self.post_message(self.RowClicked(self, row))


class AuditScreen(ModalScreen[Optional[str]]):
    """Výsledek analýzy sítě. Enter = přejít na zařízení, s = uložit zprávu, Esc = zavřít."""

    BINDINGS = [
        Binding("escape,q,f10", "close", show=False),
        Binding("s", "save", show=False),
    ]

    def __init__(self, findings: list, checked: int) -> None:  # list[audit.Finding]
        super().__init__()
        self.findings = findings
        self.checked = checked

    def summary(self) -> Text:
        from .audit import LEVELS

        t = Text(f"Prověřeno {self.checked} zařízení: ")
        if not self.findings:
            t.append("žádný problém nenalezen", style="bold #55ff55")
        for lvl in sorted(LEVELS, reverse=True):
            n = sum(1 for f in self.findings if f.level == lvl)
            if n:
                name, style = LEVELS[lvl]
                t.append(f" {n}× {name} ", style=style)
        return t

    def compose(self) -> ComposeResult:
        from textual.widgets import DataTable

        from .audit import LEVELS

        with Vertical(classes="viewer") as v:
            v.border_title = " Analýza sítě "
            v.border_subtitle = " Enter = přejít na zařízení · s = uložit zprávu · Esc = zavřít "
            yield Static(self.summary())
            table = DataTable(cursor_type="row", zebra_stripes=False, id="audit")
            table.add_columns("Závažnost", "Zařízení", "Problém", "Doporučení")
            for i, f in enumerate(self.findings):
                name, style = LEVELS[f.level]
                table.add_row(Text(name, style=style), Text(f.device), Text(f.problem), Text(f.advice, style="#c0c0c0"),
                              key=str(i))
            yield table
            self.detail = Static("", id="audit-detail")
            yield self.detail

    def on_mount(self) -> None:
        from textual.widgets import DataTable

        self.query_one(DataTable).focus()
        self._show(0)

    def _show(self, row: int) -> None:
        if 0 <= row < len(self.findings):
            f = self.findings[row]
            t = Text()
            t.append(f"{f.device} ({f.host})\n", style="bold #ffffff")
            t.append(f.problem + "\n")
            if f.advice:
                t.append("→ " + f.advice, style="#55ffff")
            self.detail.update(t)

    def on_data_table_row_highlighted(self, event) -> None:  # noqa: ANN001
        self._show(event.cursor_row)

    def on_data_table_row_selected(self, event) -> None:  # noqa: ANN001
        f = self.findings[event.cursor_row]
        self.dismiss(f.host or None)

    def action_close(self) -> None:
        self.dismiss(None)

    def report(self) -> str:
        from .audit import LEVELS

        lines = ["# Analýza sítě - LAN Commander", "", self.summary().plain, ""]
        for f in self.findings:
            lines.append(f"- **{LEVELS[f.level][0]}** - {f.device} ({f.host}): {f.problem}"
                         + (f"  \n  → {f.advice}" if f.advice else ""))
        return "\n".join(lines) + "\n"

    def action_save(self) -> None:
        import time
        from pathlib import Path

        path = Path.home() / f"lc-analyza-{time.strftime('%Y-%m-%d-%H%M')}.md"
        try:
            path.write_text(self.report(), encoding="utf-8")
        except OSError as e:
            self.app.notify(f"Uložení selhalo: {e}", severity="error")
            return
        self.app.notify(f"Zpráva uložena: {path}", title="Analýza sítě", timeout=8)


class CameraScreen(ModalScreen[None]):
    """Živý náhled kamery v textu. c = režim, mezerník = pauza, +/- = interval, ←/→ = kamera, s = uložit."""

    BINDINGS = [
        Binding("escape,q,f10,i", "close", show=False),
        Binding("c", "mode", show=False),
        Binding("space", "pause", show=False),
        Binding("plus,equals_sign", "interval(-1)", show=False),
        Binding("minus", "interval(1)", show=False),
        Binding("left", "camera(-1)", show=False),
        Binding("right,tab", "camera(1)", show=False),
        Binding("s", "save", show=False),
        Binding("r,f6", "refresh", show=False),
    ]
    INTERVALS = [0.5, 1, 2, 3, 5, 10, 30]

    def __init__(self, title: str, cameras: list[tuple[str, str]], start: int, fetch, mode: str = "blocks") -> None:  # noqa: ANN001
        super().__init__()
        self._title = title
        self.cameras = cameras
        self.idx = start
        self.fetch = fetch  # async (klíč kamery) -> bytes
        self.mode = mode
        self.paused = False
        self.interval_idx = 2  # 2 s
        self.last: Optional[bytes] = None
        self.last_size: tuple[int, int] = (0, 0)
        self.last_time = 0.0
        self.error = ""
        self._wake = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="viewer", id="camera") as v:
            v.border_title = f" {self._title} "
            v.border_subtitle = (" c = režim · mezerník = pauza · +/- = rychlost · ←/→ = kamera · "
                                 "s = uložit JPEG · Esc = zavřít ")
            yield Static("", id="cam-status")
            yield Static(Text("Načítám snímek…", style="#808080"), id="cam-img")

    def on_mount(self) -> None:
        import asyncio

        self._wake = asyncio.Event()
        self.run_worker(self._loop(), exclusive=True, group="camera")

    async def _loop(self) -> None:
        import asyncio
        import time

        while True:
            key = self.cameras[self.idx][0]
            try:
                data = await self.fetch(key)
                if key == self.cameras[self.idx][0]:
                    self.last, self.last_time, self.error = data, time.time(), ""
            except Exception as e:  # noqa: BLE001 - chyba se ukáže v okně, náhled běží dál
                self.error = str(e) or type(e).__name__
            await self._draw()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), None if self.paused else self.INTERVALS[self.interval_idx])
            except asyncio.TimeoutError:
                pass
            while self.paused and not self._wake.is_set():
                await self._wake.wait()

    async def _draw(self) -> None:
        import asyncio
        import time

        from .asciiart import MODE_LABEL, ImageError, render

        img = self.query_one("#cam-img", Static)
        name = self.cameras[self.idx][1]
        st = Text()
        st.append(f" {name}", style="bold #ffff55")
        if len(self.cameras) > 1:
            st.append(f"  [{self.idx + 1}/{len(self.cameras)}]", style="#c0c0c0")
        st.append(f"  │ {MODE_LABEL[self.mode]}")
        st.append("  │ " + ("POZASTAVENO" if self.paused else f"každé {self.INTERVALS[self.interval_idx]:g} s"),
                  style="bold #ff5555" if self.paused else "")
        if self.last_time:
            st.append(f"  │ snímek {time.strftime('%H:%M:%S', time.localtime(self.last_time))}")
        if self.last_size[0]:
            st.append(f"  │ {self.last_size[0]}×{self.last_size[1]}", style="#808080")
        if self.error:
            st.append(f"  │ {self.error}", style="bold #ff5555")
        self.query_one("#cam-status", Static).update(st)
        if self.last is None:
            if self.error:
                img.update(Text(f"Snímek nelze získat: {self.error}", style="#ff5555"))
            return
        w, h = img.content_size.width or 80, img.content_size.height or 24
        try:
            text, size = await asyncio.to_thread(render, self.last, w, h, self.mode)
        except ImageError as e:
            img.update(Text(str(e), style="#ff5555"))
            return
        self.last_size = size
        img.update(text)

    def _kick(self) -> None:
        if self._wake:
            self._wake.set()

    def on_resize(self) -> None:
        self.run_worker(self._draw(), group="camera-draw", exclusive=True)

    def action_mode(self) -> None:
        from .asciiart import MODES

        self.mode = MODES[(MODES.index(self.mode) + 1) % len(MODES)]
        self.app.cam_mode = self.mode  # type: ignore[attr-defined]
        self.run_worker(self._draw(), group="camera-draw", exclusive=True)

    def action_pause(self) -> None:
        self.paused = not self.paused
        self._kick()

    def action_interval(self, step: int) -> None:
        self.interval_idx = max(0, min(len(self.INTERVALS) - 1, self.interval_idx + step))
        self.run_worker(self._draw(), group="camera-draw", exclusive=True)

    def action_camera(self, step: int) -> None:
        if len(self.cameras) < 2:
            return
        self.idx = (self.idx + step) % len(self.cameras)
        self.last, self.last_time, self.last_size, self.error = None, 0.0, (0, 0), ""
        self.query_one("#cam-img", Static).update(Text("Načítám snímek…", style="#808080"))
        self._kick()

    def action_refresh(self) -> None:
        self._kick()

    def action_save(self) -> None:
        import re
        import time
        from pathlib import Path

        if not self.last:
            self.app.bell()
            return
        name = re.sub(r"[^\w.-]+", "_", self.cameras[self.idx][1]).strip("_") or "kamera"
        ext = ".png" if self.last[:4] == b"\x89PNG" else ".jpg"
        path = Path.home() / f"lc-{name}-{time.strftime('%Y-%m-%d-%H%M%S')}{ext}"
        try:
            path.write_bytes(self.last)
        except OSError as e:
            self.app.notify(f"Uložení selhalo: {e}", severity="error")
            return
        self.app.notify(f"Snímek uložen: {path}", title="Kamera", timeout=8)

    def action_close(self) -> None:
        self.workers.cancel_group(self, "camera")
        self.dismiss(None)


class KindFilterDialog(ModalScreen[Optional[set]]):
    """Filtr typů zařízení: [x] / [ ] u každého typu. Mezerník / klik = zaškrtnout, a = vše/nic, Enter = použít."""

    BINDINGS = [
        Binding("escape,f4,f10", "cancel", show=False),
        Binding("enter", "apply", show=False, priority=True),
        Binding("space", "toggle", show=False),
        Binding("a,asterisk", "toggle_all", show=False),
        *ARROWS,
    ]

    def __init__(self, kinds: list[tuple[str, str, int]], selected: set[str], total: int) -> None:
        """kinds: (typ, název, počet zařízení); selected prázdné = všechny."""
        super().__init__()
        self.kinds = kinds
        self.selected = set(selected) or {k for k, _, _ in kinds}
        self.total = total
        self._width = max(len(label) for _, label, _ in kinds) + 2

    def _prompt(self, kind: str, label: str, n: int) -> Text:
        on = kind in self.selected
        t = Text()
        t.append("[x] " if on else "[ ] ", style="bold #ffff55 on #000080" if on else "#000000")
        t.append(label.ljust(self._width), style="bold #000000" if on else "#005f5f")
        t.append(f"{n:>4}", style="#000000" if n else "#005f5f")
        return t

    def compose(self) -> ComposeResult:
        opts = [Option(self._prompt(k, label, n), id=k) for k, label, n in self.kinds]
        with Vertical(classes="menu", id="kind-filter") as v:
            v.border_title = " Zobrazit typy zařízení "
            v.border_subtitle = " mezerník · a = vše/nic · Enter "
            yield _edge_list(OptionList)(*opts, id="kinds")
            with Horizontal(classes="buttons"):
                yield Button(Text("[ Použít ]"), id="apply")
                yield Button(self._all_label(), id="all")
                yield Button(Text("[ Zrušit ]"), id="cancel")

    def on_mount(self) -> None:
        self.query_one("#kinds", OptionList).focus()

    def _all_label(self) -> Text:
        """Tlačítko přepíná: vše zaškrtnuté -> [ Nic ], jinak [ Vše ]."""
        return Text("[ Nic ]" if self.selected == {k for k, _, _ in self.kinds} else "[ Vše ]")

    def _redraw(self) -> None:
        ol = self.query_one("#kinds", OptionList)
        for k, label, n in self.kinds:
            ol.replace_option_prompt(k, self._prompt(k, label, n))
        self.query_one("#all", Button).label = self._all_label()

    def action_toggle(self) -> None:
        ol = self.query_one("#kinds", OptionList)
        if self.focused is not ol or ol.highlighted is None:
            if isinstance(self.focused, Button):
                self.focused.press()
            return
        self.selected ^= {self.kinds[ol.highlighted][0]}
        self._redraw()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.selected ^= {event.option.id}  # klik myší
        self._redraw()

    def action_toggle_all(self) -> None:
        allk = {k for k, _, _ in self.kinds}
        self.selected = set() if self.selected == allk else allk
        self._redraw()

    def _done(self) -> None:
        if not self.selected:
            self.app.bell()
            self.app.notify("Zaškrtněte aspoň jeden typ.", severity="warning")
            return
        self.dismiss(set(self.selected))

    def action_apply(self) -> None:
        if isinstance(self.focused, Button):
            self.focused.press()
        else:
            self._done()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "apply":
            self._done()
        elif event.button.id == "all":
            self.action_toggle_all()  # jen přepne zaškrtnutí, použije se až Enter / [ Použít ]
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ClientsScreen(ModalScreen[None]):
    """Připojení klienti AP / routeru. Obnovuje se sám; d = odpojit, Enter = podrobnosti, o = řazení."""

    BINDINGS = [
        Binding("escape,q,f10,k", "close", show=False),
        Binding("d,delete,f8", "kick", show=False),
        Binding("enter", "details", show=False, priority=True),
        Binding("r,f6", "refresh", show=False),
        Binding("o", "sort", show=False),
        Binding("w", "wired", show=False),
    ]
    SORTS = [("signal", "signálu"), ("name", "názvu"), ("ip", "IP"), ("where", "připojení"), ("uptime", "doby")]
    COLS = [("name", "Název"), ("ip", "IP"), ("mac", "MAC"), ("where", "Připojení"), ("ssid", "SSID"),
            ("band", "Pásmo"), ("signal", "Signál"), ("rate", "Rychlost ↓/↑"), ("uptime", "Doba"),
            ("bytes", "Přeneseno ↓/↑")]
    INTERVAL = 5.0

    def __init__(self, title: str, fetch, kick) -> None:  # noqa: ANN001 - async () -> list[Client]; async (Client)
        super().__init__()
        self._title = title
        self.fetch = fetch
        self.kick = kick
        self.clients: list = []
        self.error = ""
        self.updated = 0.0
        self.sort_idx = 0
        self.show_wired = True
        self._wake = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="viewer", id="clients-box") as v:
            v.border_title = f" {self._title} "
            v.border_subtitle = (" d = odpojit · Enter = podrobnosti · o = řazení · w = skrýt kabel · "
                                 "r = obnovit · Esc ")
            yield Static("", id="clients-status")
            table = DataTableBase(cursor_type="row", id="clients")
            for key, label in self.COLS:
                table.add_column(label, key=key)
            yield table

    def on_mount(self) -> None:
        import asyncio

        self._wake = asyncio.Event()
        self.query_one("#clients", DataTableBase).focus()
        self.run_worker(self._loop(), exclusive=True, group="clients")

    async def _loop(self) -> None:
        import asyncio
        import time

        while True:
            try:
                self.clients = await self.fetch()
                self.error, self.updated = "", time.time()
            except Exception as e:  # noqa: BLE001 - chyba se ukáže v okně, obnova běží dál
                self.error = str(e) or type(e).__name__
            self._fill()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), self.INTERVAL)
            except asyncio.TimeoutError:
                pass

    def _sorted(self) -> list:
        key = self.SORTS[self.sort_idx][0]
        cl = [c for c in self.clients if self.show_wired or not c.wired]
        if key == "signal":  # nejslabší nahoře - ti dělají problémy; kabel na konec
            return sorted(cl, key=lambda c: (c.wired, c.signal if c.signal is not None else 0, c.name.lower()))
        if key == "ip":
            def ipkey(c):  # noqa: ANN001, ANN202
                try:
                    return (0, int(ipaddress.ip_address(c.ip)))
                except ValueError:
                    return (1, 0)
            return sorted(cl, key=ipkey)
        if key == "uptime":
            return sorted(cl, key=lambda c: -(c.uptime or 0))
        return sorted(cl, key=lambda c: (str(getattr(c, key) or "").lower() or "￿", c.mac))

    def _fill(self) -> None:
        import time

        from .fmt import fmt_bytes, fmt_uptime

        table = self.query_one("#clients", DataTableBase)
        cur = None
        if table.row_count and table.cursor_row is not None and table.cursor_row < table.row_count:
            cur = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
        table.clear()
        rows = self._sorted()
        for c in rows:
            if c.signal is None:
                sig = Text("kabel" if c.wired else "", style="#808080")
            else:
                sig = Text(f"{c.signal} dBm", justify="right",
                           style="#55ff55" if c.signal >= -65 else ("bold #ffff55" if c.signal >= -75 else "bold #ff5555"))
            rate = ""
            if c.tx_rate or c.rx_rate:
                rate = f"{c.tx_rate or 0:.0f}/{c.rx_rate or 0:.0f} Mb/s"
            byt = f"{fmt_bytes(c.tx_bytes)}/{fmt_bytes(c.rx_bytes)}" if c.tx_bytes or c.rx_bytes else ""
            table.add_row(Text(c.name or "?", style="" if c.name else "#808080"), c.ip, c.mac, c.where, c.ssid,
                          c.band, sig, Text(rate, justify="right"), fmt_uptime(c.uptime) if c.uptime else "",
                          Text(byt, justify="right"), key=c.key)
        if cur is not None:
            idx = next((i for i, c in enumerate(rows) if c.key == cur), None)
            if idx is not None:
                table.move_cursor(row=idx, animate=False)
        wifi = sum(1 for c in self.clients if not c.wired)
        wired = len(self.clients) - wifi
        st = Text()
        st.append(f" Wi-Fi {wifi}", style="bold #ffff55")
        st.append(f" · kabel/ostatní {wired}" + ("" if self.show_wired else " (skryté)"))
        st.append(f"  │ řazení podle {self.SORTS[self.sort_idx][1]}")
        if self.updated:
            st.append(f"  │ stav {time.strftime('%H:%M:%S', time.localtime(self.updated))}, každých {self.INTERVAL:g} s")
        if self.error:
            st.append(f"  │ {self.error}", style="bold #ff5555")
        self.query_one("#clients-status", Static).update(st)

    def current(self):  # noqa: ANN201 - Client | None
        table = self.query_one("#clients", DataTableBase)
        if not table.row_count:
            return None
        key = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
        return next((c for c in self.clients if c.key == key), None)

    def action_refresh(self) -> None:
        if self._wake:
            self._wake.set()

    def action_sort(self) -> None:
        self.sort_idx = (self.sort_idx + 1) % len(self.SORTS)
        self._fill()

    def action_wired(self) -> None:
        self.show_wired = not self.show_wired
        self._fill()

    def on_data_table_header_selected(self, event: DataTableBase.HeaderSelected) -> None:
        keys = [k for k, _ in self.SORTS]
        col = {"mac": "name", "ssid": "where", "band": "where", "rate": "signal", "bytes": "uptime"}.get(
            str(event.column_key.value), str(event.column_key.value))
        if col in keys:
            self.sort_idx = keys.index(col)
            self._fill()

    def action_details(self) -> None:
        import json

        c = self.current()
        if c is None:
            return
        self.app.push_screen(TextViewer(f"Klient {c.name or c.mac}",
                                        json.dumps(c.raw, indent=2, ensure_ascii=False, default=str)))

    def action_kick(self) -> None:
        c = self.current()
        if c is None:
            return
        if not c.can_kick:
            self.app.bell()
            self.app.notify(f"{c.name or c.mac}: připojení kabelem (nebo mimo Wi-Fi) se odpojit nedá.",
                            severity="warning")
            return

        async def do() -> None:
            try:
                await self.kick(c)
            except Exception as e:  # noqa: BLE001
                self.app.notify(f"Odpojení {c.name or c.mac} selhalo: {e}", severity="error", timeout=8)
                return
            self.app.notify(f"Odpojeno: {c.name or c.mac} (Wi-Fi klient se obvykle hned připojí znovu, "
                            "případně k jinému AP).", title="Klienti", timeout=6)
            self.action_refresh()

        def answer(ok: Optional[bool]) -> None:
            if ok:
                self.run_worker(do(), group="clients-kick")

        self.app.push_screen(ConfirmDialog(
            "Odpojit klienta", f"Odpojit {c.name or '?'} ({c.mac}{', ' + c.ip if c.ip else ''}) od {c.where or 'AP'}?\n\n"
            "Klient se odpojí z Wi-Fi (deauth). Obvykle se hned znovu připojí - hodí se to např. k přesunu "
            "na bližší AP nebo k vyřešení zaseknutého spojení."), answer)

    def action_close(self) -> None:
        self.workers.cancel_group(self, "clients")
        self.dismiss(None)


class PortsScreen(ModalScreen[None]):
    """Porty switche / brány: stav, rychlost, provoz, PoE a co je připojené. Obnovuje se sám."""

    BINDINGS = [
        Binding("escape,q,f10,P", "close", show=False),
        Binding("enter", "details", show=False, priority=True),
        Binding("r,f6", "refresh", show=False),
        Binding("o", "sort", show=False),
        Binding("d", "down", show=False),
    ]
    SORTS = [("port", "čísla portu"), ("traffic", "provozu"), ("connected", "připojení")]
    COLS = [("port", "Port"), ("label", "Název"), ("state", "Stav"), ("speed", "Rychlost"), ("rx", "Přijímá"),
            ("tx", "Odesílá"), ("rxb", "Přijato"), ("txb", "Odesláno"), ("poe", "PoE"), ("err", "Chyby / zahozené"),
            ("connected", "Připojeno")]
    INTERVAL = 10.0

    def __init__(self, title: str, fetch) -> None:  # noqa: ANN001 - async () -> list[Port]
        super().__init__()
        self._title = title
        self.fetch = fetch
        self.ports: list = []
        self.error = ""
        self.updated = 0.0
        self.sort_idx = 0
        self.show_down = True
        self._wake = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="viewer", id="ports-box") as v:
            v.border_title = f" {self._title} "
            v.border_subtitle = (" Přijímá / odesílá z pohledu portu · Enter = podrobnosti · o = řazení · "
                                 "d = skrýt porty bez linky · r = obnovit · Esc ")
            yield Static("", id="ports-status")
            table = DataTableBase(cursor_type="row", id="ports")
            for key, label in self.COLS:
                table.add_column(label, key=key)
            yield table

    def on_mount(self) -> None:
        import asyncio

        self._wake = asyncio.Event()
        self.query_one("#ports", DataTableBase).focus()
        self.run_worker(self._loop(), exclusive=True, group="ports")

    async def _loop(self) -> None:
        import asyncio
        import time

        while True:
            try:
                self.ports = await self.fetch()
                self.error, self.updated = "", time.time()
            except Exception as e:  # noqa: BLE001 - chyba se ukáže v okně, obnova běží dál
                self.error = str(e) or type(e).__name__
            self._fill()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), self.INTERVAL)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _num(p) -> tuple:  # noqa: ANN001
        return (0, int(p.name)) if p.name.isdigit() else (1, p.name)

    def _sorted(self) -> list:
        ports = [p for p in self.ports if self.show_down or p.up]
        key = self.SORTS[self.sort_idx][0]
        if key == "traffic":
            return sorted(ports, key=lambda p: (-((p.rx_rate or 0) + (p.tx_rate or 0)), self._num(p)))
        if key == "connected":
            return sorted(ports, key=lambda p: (not p.connected, p.connected.lower(), self._num(p)))
        return sorted(ports, key=self._num)

    def _fill(self) -> None:
        import time

        from .fmt import fmt_bytes, rate_text

        table = self.query_one("#ports", DataTableBase)
        cur = None
        if table.row_count and table.cursor_row is not None and table.cursor_row < table.row_count:
            cur = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
        table.clear()
        rows = self._sorted()
        for p in rows:
            if not p.enabled:
                st = Text("vypnutý", style="#808080")
            elif p.up:
                st = Text("linka", style="bold #55ff55")
            else:
                st = Text("bez linky", style="#808080")
            speed = Text(p.speed + ("" if p.duplex or not p.up else " half"),
                         style="bold #ffff55" if p.up and (not p.duplex or p.speed.endswith(" M")) else "")
            poe = Text("" if p.poe is None else (f"{p.poe:.1f} W" if p.poe else "-"), justify="right")
            if p.errors:
                err = Text(f"{p.errors}", style="bold #ff5555", justify="right")
                if p.dropped:
                    err.append(f" +{p.dropped} zahoz.", style="#808080")
            else:
                err = Text(f"{p.dropped} zahoz." if p.dropped else "", style="#808080", justify="right")
            name = Text(p.name, style="bold" if p.uplink else "")
            table.add_row(name, p.label, st, speed, rate_text(p.rx_rate), rate_text(p.tx_rate),
                          # bez linky čítače nic neříkají (SFP slot sdílený s jiným portem má jeho čísla)
                          Text(fmt_bytes(p.rx_bytes) if p.up and p.rx_bytes else "", justify="right"),
                          Text(fmt_bytes(p.tx_bytes) if p.up and p.tx_bytes else "", justify="right"),
                          poe, err, Text(p.connected, style="bold #55ffff" if p.uplink else ""), key=p.key)
        if cur is not None:
            idx = next((i for i, p in enumerate(rows) if p.key == cur), None)
            if idx is not None:
                table.move_cursor(row=idx, animate=False)
        up = sum(1 for p in self.ports if p.up)
        watts = sum(p.poe or 0 for p in self.ports)
        st = Text()
        st.append(f" linka {up}/{len(self.ports)}", style="bold #ffff55")
        if watts:
            st.append(f" · PoE {watts:.1f} W")
        if not self.show_down:
            st.append(" · porty bez linky skryté")
        st.append(f"  │ řazení podle {self.SORTS[self.sort_idx][1]}")
        if self.updated:
            st.append(f"  │ stav {time.strftime('%H:%M:%S', time.localtime(self.updated))}, každých {self.INTERVAL:g} s")
        if self.error:
            st.append(f"  │ {self.error}", style="bold #ff5555")
        self.query_one("#ports-status", Static).update(st)

    def current(self):  # noqa: ANN201 - Port | None
        table = self.query_one("#ports", DataTableBase)
        if not table.row_count:
            return None
        key = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
        return next((p for p in self.ports if p.key == key), None)

    def action_refresh(self) -> None:
        if self._wake:
            self._wake.set()

    def action_sort(self) -> None:
        self.sort_idx = (self.sort_idx + 1) % len(self.SORTS)
        self._fill()

    def action_down(self) -> None:
        self.show_down = not self.show_down
        self._fill()

    def on_data_table_header_selected(self, event: DataTableBase.HeaderSelected) -> None:
        col = {"rx": "traffic", "tx": "traffic", "rxb": "traffic", "txb": "traffic"}.get(
            str(event.column_key.value), str(event.column_key.value))
        keys = [k for k, _ in self.SORTS]
        if col in keys:
            self.sort_idx = keys.index(col)
            self._fill()

    def action_details(self) -> None:
        import json

        p = self.current()
        if p is None:
            return
        self.app.push_screen(TextViewer(f"Port {p.name}" + (f" ({p.label})" if p.label else ""),
                                        json.dumps(p.raw, indent=2, ensure_ascii=False, default=str)))

    def action_close(self) -> None:
        self.workers.cancel_group(self, "ports")
        self.dismiss(None)
