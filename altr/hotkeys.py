"""Parseo de atajos tipo "ctrl+alt+r" a (modificadores, código de tecla virtual).

Los valores son los de la API de Windows (RegisterHotKey), pero el parseo no
toca ninguna API: se puede probar en cualquier sistema.
"""
from __future__ import annotations

from dataclasses import dataclass

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

HYPR_MOD_SHIFT = 1
HYPR_MOD_CTRL = 4
HYPR_MOD_ALT = 8
HYPR_MOD_SUPER = 64

_MODS = {
    "alt": MOD_ALT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "shift": MOD_SHIFT, "win": MOD_WIN, "windows": MOD_WIN, "super": MOD_WIN,
}

_NAMED = {
    "space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "pause": 0x13, "printscreen": 0x2C,
}
# Teclas de puntuación por su nombre (para no depender del teclado del usuario).
_NAMED.update({"comma": 0xBC, "period": 0xBE, "minus": 0xBD, "plus": 0xBB,
               "semicolon": 0xBA, "slash": 0xBF})


class HotkeyError(ValueError):
    pass


def parse_hotkey(text: str) -> tuple[int, int]:
    parts = [p.strip().lower() for p in text.split("+") if p.strip()]
    if not parts:
        raise HotkeyError("está vacío")
    *mod_names, key = parts
    mods = 0
    for m in mod_names:
        if m not in _MODS:
            raise HotkeyError(f"'{m}' no es un modificador válido (usá alt, ctrl, shift o win)")
        mods |= _MODS[m]
    if key in _MODS:
        raise HotkeyError("falta la tecla final (por ejemplo \"alt+r\")")
    if len(key) == 1 and key.isascii() and key.isalpha():
        vk = ord(key.upper())
    elif len(key) == 1 and key.isascii() and key.isdigit():
        vk = ord(key)
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key in _NAMED:
        vk = _NAMED[key]
    else:
        raise HotkeyError(f"no conozco la tecla '{key}'")
    if mods == 0 and not (key.startswith("f") and key[1:].isdigit()):
        raise HotkeyError("necesita al menos un modificador (alt, ctrl, shift o win)")
    return mods, vk


_VK_TO_HYPR = {
    0x20: "SPACE", 0x0D: "RETURN", 0x09: "TAB", 0x1B: "ESCAPE",
    0x08: "BACKSPACE", 0x2E: "DELETE", 0x2D: "INSERT",
    0x24: "HOME", 0x23: "END", 0x21: "PAGE_UP", 0x22: "PAGE_DOWN",
    0x25: "LEFT", 0x26: "UP", 0x27: "RIGHT", 0x28: "DOWN",
    0x13: "PAUSE", 0x2C: "PRINT",
    0xBC: "COMMA", 0xBE: "PERIOD", 0xBD: "MINUS", 0xBB: "PLUS",
    0xBA: "SEMICOLON", 0xBF: "SLASH",
}

_HYPR_KEY_ALIASES = {
    "enter": "return", "esc": "escape",
    "prior": "page_up", "pageup": "page_up",
    "next": "page_down", "pagedown": "page_down",
    "printscreen": "print", "del": "delete", "ins": "insert",
    "bksp": "backspace",
}

_MOD_TO_HYPR = (
    (MOD_CONTROL, "CTRL", HYPR_MOD_CTRL),
    (MOD_ALT, "ALT", HYPR_MOD_ALT),
    (MOD_SHIFT, "SHIFT", HYPR_MOD_SHIFT),
    (MOD_WIN, "SUPER", HYPR_MOD_SUPER),
)


def normalize_hyprland_key(key: str) -> str:
    """Normaliza un nombre de tecla de Hyprland/XKB para comparar atajos."""
    k = key.strip().lower()
    return _HYPR_KEY_ALIASES.get(k, k)


@dataclass(frozen=True)
class HyprlandHotkey:
    """Atajo validado listo para Hyprland (Lua, .conf y comparación en hyprctl -j binds)."""
    mods: tuple[str, ...]
    key: str
    modmask: int

    @property
    def lua_combo(self) -> str:
        return " + ".join((*self.mods, self.key))

    @property
    def conf_mods(self) -> str:
        return " ".join(self.mods)

    @property
    def norm_key(self) -> str:
        return normalize_hyprland_key(self.key)


def to_hyprland(text: str) -> HyprlandHotkey:
    """Convierte un atajo tipo 'ctrl+alt+r' al formato de Hyprland (pasa por parse_hotkey)."""
    mods, vk = parse_hotkey(text)
    h_mods: list[str] = []
    mask = 0
    for bit, name, hbit in _MOD_TO_HYPR:
        if mods & bit:
            h_mods.append(name)
            mask |= hbit
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        key = chr(vk)
    elif 0x70 <= vk <= 0x87:
        key = f"F{vk - 0x70 + 1}"
    elif vk in _VK_TO_HYPR:
        key = _VK_TO_HYPR[vk]
    else:
        raise HotkeyError(f"tecla no soportada en Hyprland ({vk:#x})")
    return HyprlandHotkey(tuple(h_mods), key, mask)
