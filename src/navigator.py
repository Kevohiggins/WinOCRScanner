import ctypes
import ctypes.wintypes
import logging
import time
import unicodedata
import winsound
import win32api
import win32con

logger = logging.getLogger(__name__)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

LRESULT = ctypes.c_longlong
if ctypes.sizeof(ctypes.c_void_p) == 4: LRESULT = ctypes.c_long

# --- ESTRUCTURAS DE BAJO NIVEL PARA EL TECLADO ---
class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.wintypes.DWORD),
        ("scanCode", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))
    ]

HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.POINTER(KBDLLHOOKSTRUCT))

# --- ESTRUCTURAS DE BAJO NIVEL PARA EL MOUSE (SENDINPUT) ---
PUL = ctypes.POINTER(ctypes.c_ulong)
class MouseInput(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", PUL)]
class Input_I(ctypes.Union):
    _fields_ = [("mi", MouseInput)]
class Input(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("ii", Input_I)]

# Constantes de hardware para Mouse
INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010

SPECIAL_VK = {
    "enter": 0x0D, "esc": 0x1B, "space": 0x20, "tab": 0x09, "backspace": 0x08,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "page up": 0x21, "page down": 0x22,
    "insert": 0x2D, "delete": 0x2E, "capslock": 0x14,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "apps": 0x5D, "menu": 0x5D, "shift": 0x10, "ctrl": 0x11, "alt": 0x12
}

# Constantes de máscara para modificadores
MOD_SHIFT = 1 << 0
MOD_CTRL  = 1 << 1
MOD_ALT   = 1 << 2

def string_to_hotkey(s, default_s=""):
    s = s.lower().strip()
    if not s: s = default_s.lower()
    parts = [p.strip() for p in s.split('+')]
    vk = SPECIAL_VK.get(parts[-1], user32.VkKeyScanW(ord(parts[-1][0])) & 0xFF if len(parts[-1])==1 else 0)
    mask = 0
    if "shift" in parts: mask |= MOD_SHIFT
    if "ctrl" in parts or "control" in parts: mask |= MOD_CTRL
    if "alt" in parts or "menu" in parts: mask |= MOD_ALT
    return vk, mask

class ElementNavigator:
    def __init__(self, tts, config, offset_x=0, offset_y=0, rescan_callback=None, poll_callback=None):
        self.tts = tts; self.config = config; self.offset_x = offset_x; self.offset_y = offset_y
        self.rescan_callback = rescan_callback
        self.poll_callback = poll_callback
        self.elements = []; self.index = -1; self._hook = None; self._running = False
        self._thread_id = None
        self._hotkey_actions = {}
        self.word_index = -1

    def _precompute_hotkeys(self):
        # Mapa de acciones basado en configuración
        actions = {
            "key_double": ("shift+enter", self._on_double),
            "key_right":  ("apps", self._on_right),
            "key_click":  ("enter", self._on_left),
            "key_next":   ("down", self._on_next),
            "key_prev":   ("up", self._on_prev),
            "key_exit":   ("esc", self._on_exit),
            "key_copy":   ("ctrl+c", self._on_copy),
            "key_first":  ("home", self._on_first),
            "key_last":   ("end", self._on_last),
            "key_word_next": ("right", self._on_word_next),
            "key_word_prev": ("left", self._on_word_prev),
            "key_repeat": ("space", self._on_repeat)
        }
        
        self._hotkey_actions = {}
        for cid, (default, func) in actions.items():
            vk, mask = string_to_hotkey(self.config.get(cid, ""), default)
            if vk != 0:
                self._hotkey_actions[vk] = self._hotkey_actions.get(vk, [])
                self._hotkey_actions[vk].append((mask, func))

    def navigate(self, elements):
        if not elements: return
        self._precompute_hotkeys()
        self.elements = elements; self.index = -1; self._running = True
        self._callback = HOOKPROC(self._hook_callback)
        self._hook = user32.SetWindowsHookExW(13, self._callback, kernel32.GetModuleHandleW(None), 0)
        if not self._hook: self._hook = user32.SetWindowsHookExW(13, self._callback, None, 0)
        
        # Auto-anunciar el primer elemento para confirmar que la navegación inició
        self._on_next()

        if self.config.get("auto_rescan_periodic", False) and self.poll_callback:
            import threading
            threading.Thread(target=self._periodic_poll_loop, daemon=True).start()

        self._thread_id = kernel32.GetCurrentThreadId()
        msg = ctypes.wintypes.MSG()
        while self._running and user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self._thread_id = None

    def _stop(self):
        self._running = False
        if self._hook: 
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)

    def _periodic_poll_loop(self):
        interval = max(1.0, float(self.config.get("auto_rescan_interval", 3)))
        while self._running:
            time.sleep(interval)
            if not self._running:
                break
            new_els = self.poll_callback()
            if not self._running or not new_els:
                continue
            if [e.text for e in new_els] != [e.text for e in self.elements]:
                cur_text = self.elements[self.index].text if 0 <= self.index < len(self.elements) else None
                new_idx = next((i for i, e in enumerate(new_els) if e.text == cur_text), None) if cur_text else None
                self.elements = new_els
                self.index = new_idx if new_idx is not None else min(max(0, self.index), len(new_els) - 1)
                self.word_index = -1

    def _get_current_mask(self):
        mask = 0
        if (win32api.GetKeyState(win32con.VK_SHIFT) & 0x8000): mask |= MOD_SHIFT
        if (win32api.GetKeyState(win32con.VK_CONTROL) & 0x8000): mask |= MOD_CTRL
        if (win32api.GetKeyState(win32con.VK_MENU) & 0x8000): mask |= MOD_ALT
        return mask

    def _hook_callback(self, nCode, wParam, lParam):
        if nCode >= 0 and wParam == win32con.WM_KEYDOWN:
            if self._handle_key(lParam.contents.vkCode): return 1
        return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

    def _handle_key(self, vk):
        current_mask = self._get_current_mask()
        if vk in self._hotkey_actions:
            for target_mask, func in self._hotkey_actions[vk]:
                if current_mask == target_mask:
                    return func()

        if current_mask in (0, MOD_SHIFT):
            ch_code = user32.MapVirtualKeyW(vk, 2) & 0xFFFF
            if ch_code:
                ch = chr(ch_code).lower()
                if ch.isalnum():
                    return self._on_first_letter(ch)

        return False

    def _strip_accents(self, s):
        return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")

    def _on_first_letter(self, ch):
        if not self.elements:
            return True
        target = self._strip_accents(ch.lower())
        n = len(self.elements)
        start = (self.index + 1) % n
        for offset in range(n):
            idx = (start + offset) % n
            text = (self.elements[idx].text or "").strip()
            if text and self._strip_accents(text[0].lower()) == target:
                self.index = idx
                self.word_index = -1
                self._announce()
                return True
        try:
            winsound.PlaySound("SystemAsterisk", winsound.SND_ALIAS | winsound.SND_ASYNC)
        except Exception:
            pass
        return True

    def _on_next(self): self.word_index = -1; self.index = (self.index+1)%len(self.elements); self._announce(); return True
    def _on_prev(self): self.word_index = -1; self.index = (self.index-1)%len(self.elements); self._announce(); return True
    def _on_first(self): self.word_index = -1; self.index = 0; self._announce(); return True
    def _on_last(self): self.word_index = -1; self.index = len(self.elements) - 1; self._announce(); return True
    
    def _on_repeat(self):
        current_time = time.time()
        if hasattr(self, '_last_repeat_time') and (current_time - self._last_repeat_time) < 0.5:
            self._spell_current()
            self._last_repeat_time = 0
        else:
            self._last_repeat_time = current_time
            self._announce()
        return True

    def _spell_current(self):
        if hasattr(self, '_last_announced_text'):
            text = self._last_announced_text
            spelled = "; ".join([c if not c.isspace() else "espacio" for c in text])
            self.tts.speak(spelled, interrupt=True)

    def _on_skip(self, amount):
        if not self.elements: return
        self.word_index = -1
        self.index = (self.index + amount) % len(self.elements)
        self._announce(); return True

    def _on_word_next(self):
        if not self.elements or not (0 <= self.index < len(self.elements)): return True
        el = self.elements[self.index]
        words = getattr(el, 'words_list', [])
        if not words: return True
        self.word_index += 1
        if self.word_index >= len(words):
            self._on_next()
            if self.elements and (0 <= self.index < len(self.elements)):
                next_el = self.elements[self.index]
                if getattr(next_el, 'words_list', []):
                    self.word_index = 0
                    self.tts.speak(next_el.words_list[self.word_index]["text"], interrupt=True)
            return True
        self.tts.speak(words[self.word_index]["text"], interrupt=True)
        return True

    def _on_word_prev(self):
        if not self.elements or not (0 <= self.index < len(self.elements)): return True
        el = self.elements[self.index]
        words = getattr(el, 'words_list', [])
        if not words: return True
        if self.word_index <= 0:
            self._on_prev()
            if self.elements and (0 <= self.index < len(self.elements)):
                prev_el = self.elements[self.index]
                if getattr(prev_el, 'words_list', []):
                    self.word_index = len(prev_el.words_list) - 1
                    self.tts.speak(prev_el.words_list[self.word_index]["text"], interrupt=True)
            return True
        self.word_index -= 1
        self.tts.speak(words[self.word_index]["text"], interrupt=True)
        return True
    def _on_left(self): self._click("left"); return True
    def _on_double(self): self._click("double"); return True
    def _on_right(self): self._click("right"); return True
    def _on_exit(self): self.tts.speak("Cerrado."); self._stop(); return True
    
    def _on_copy(self):
        if hasattr(self, '_last_announced_text'):
            import wx
            text = self._last_announced_text
            def do_copy():
                if wx.TheClipboard.Open():
                    wx.TheClipboard.SetData(wx.TextDataObject(text))
                    wx.TheClipboard.Flush()
                    wx.TheClipboard.Close()
                    self.tts.speak("Copiado.", interrupt=True)
                else:
                    self.tts.speak("Error al abrir portapapeles.", interrupt=True)
            wx.CallAfter(do_copy)
        return True

    def _announce(self):
        if 0 <= self.index < len(self.elements):
            el = self.elements[self.index]
            text = el.text
            if self.config.get("translate_enabled"):
                from translator import translator_instance
                from_code = self.config.get("translate_from", "en")
                to_code = self.config.get("translate_to", "es")
                text = translator_instance.translate(
                    text, from_code, to_code, 
                    translate_type=self.config.get("translate_type", "disabled"),
                    service=self.config.get("translate_service", "google"),
                    swap=self.config.get("translate_swap", False)
                )
            
            self._last_announced_text = text
            self.tts.speak(f"{text} {self.index+1} de {len(self.elements)}", interrupt=True)

    def _click(self, mode):
        if 0 <= self.index < len(self.elements):
            el = self.elements[self.index]
            
            # 1. Movemos el mouse físicamente a la coordenada
            if getattr(self, 'word_index', -1) >= 0 and getattr(el, 'words_list', []) and self.word_index < len(el.words_list):
                w = el.words_list[self.word_index]
                abs_x = int(self.offset_x + w['x'] + w['w']/2.0)
                abs_y = int(self.offset_y + w['y'] + w['h']/2.0)
            else:
                abs_x = int(self.offset_x + el.center_x)
                abs_y = int(self.offset_y + el.center_y)
            user32.SetCursorPos(abs_x, abs_y)
            
            time.sleep(0.05) # Pausa micro para que el OS registre el movimiento
            
            # 2. Función interna para inyectar click de hardware
            def send_click(down_flag, up_flag):
                extra = ctypes.pointer(ctypes.c_ulong(0))
                
                # Presionar
                ii_down = Input_I()
                ii_down.mi = MouseInput(0, 0, 0, down_flag, 0, extra)
                cmd_down = Input(INPUT_MOUSE, ii_down)
                user32.SendInput(1, ctypes.byref(cmd_down), ctypes.sizeof(Input))
                
                time.sleep(0.02) # El humano más rápido del mundo tarda 20ms en soltar un click
                
                # Soltar
                ii_up = Input_I()
                ii_up.mi = MouseInput(0, 0, 0, up_flag, 0, extra)
                cmd_up = Input(INPUT_MOUSE, ii_up)
                user32.SendInput(1, ctypes.byref(cmd_up), ctypes.sizeof(Input))

            # 3. Ejecutar según el modo
            m_text = "izquierdo"
            if mode == "left":
                send_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
            elif mode == "double":
                m_text = "doble"
                send_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
                time.sleep(0.05)
                send_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
            elif mode == "right":
                m_text = "derecho"
                send_click(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)

            self.tts.speak(f"Click {m_text}")
            self._stop()
            
            # Auto-rescan logic
            if self.config.get("auto_rescan_after_click", False) and self.rescan_callback:
                delay = self.config.get("auto_rescan_delay", 5) / 10.0
                def do_rescan():
                    time.sleep(delay)
                    self.rescan_callback()
                import threading
                threading.Thread(target=do_rescan, daemon=True).start()