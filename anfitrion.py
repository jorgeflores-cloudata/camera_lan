"""Ventana local que controla cuándo puede compartirse la cámara."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import errno
from functools import lru_cache
from io import BytesIO
import ipaddress
import os
from queue import Empty, SimpleQueue
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import cv2
from PIL import Image, ImageDraw, ImageTk

from acceso import Acceso
from calidad import ETIQUETAS, FPS_MAXIMOS, PERFILES as _CALIDADES, limitar_calidad
from descubrimiento import AnuncioLAN
from transporte import ErrorConexion, Servidor
from version import __version__


_ETIQUETAS_CALIDAD = {etiqueta: valor for valor, etiqueta in ETIQUETAS.items()}
_TIEMPO_EVENTO = 2


@lru_cache(maxsize=1)
def _apis_escritorio():
    if os.name != "nt":
        return None
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel.ProcessIdToSessionId.restype = wintypes.BOOL
        kernel.WTSGetActiveConsoleSessionId.argtypes = []
        kernel.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user.OpenInputDesktop.restype = wintypes.HANDLE
        user.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        user.GetUserObjectInformationW.restype = wintypes.BOOL
        user.CloseDesktop.argtypes = [wintypes.HANDLE]
        user.CloseDesktop.restype = wintypes.BOOL
        return kernel, user
    except (AttributeError, OSError):
        return None


def _escritorio_disponible() -> bool:
    """Acepta solo el escritorio de entrada normal del equipo físico."""
    apis = _apis_escritorio()
    if apis is None:
        return False
    kernel, user = apis
    try:
        sesion = wintypes.DWORD()
        if not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(sesion)):
            return False
        if sesion.value != kernel.WTSGetActiveConsoleSessionId():
            return False

        escritorio = user.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not escritorio:
            return False
        try:
            nombre = ctypes.create_unicode_buffer(256)
            requerido = wintypes.DWORD()
            return bool(
                user.GetUserObjectInformationW(
                    escritorio, 2, nombre, ctypes.sizeof(nombre), ctypes.byref(requerido)
                ) and nombre.value.casefold() == "default"  # UOI_NAME
            )
        finally:
            user.CloseDesktop(escritorio)
    except (AttributeError, OSError):
        return False


def _direcciones_locales() -> list[str]:
    try:
        _, _, direcciones = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        return []

    return sorted({ip for ip in direcciones if not ipaddress.IPv4Address(ip).is_loopback})


def _icono(activo: bool) -> Image.Image:
    imagen = Image.new("RGBA", (64, 64))
    dibujo = ImageDraw.Draw(imagen)
    dibujo.rounded_rectangle((3, 3, 60, 60), 14, fill="#145eb5", outline="#90caff", width=2)
    dibujo.rounded_rectangle((7, 7, 56, 29), 10, fill="#227bd3")
    dibujo.line(((18, 23), (32, 43), (46, 23)), fill="#b8ddff", width=5)
    for x, y in ((18, 23), (46, 23), (32, 43)):
        dibujo.ellipse((x - 6, y - 6, x + 6, y + 6), fill="#f4faff")
    if activo:
        dibujo.ellipse((44, 44, 62, 62), fill="#ffbf47", outline="#123d70", width=3)
    return imagen


@dataclass
class _InicioSesion:
    cancelada: threading.Event
    vence: float
    calidad_maxima: str = "maxima"
    fps_maximos: int = FPS_MAXIMOS
    respondida: threading.Event = field(default_factory=threading.Event)
    aceptada: bool = False


@dataclass
class _Control:
    pausa: bool
    calidad: str
    fps: int
    vence: float
    respondido: threading.Event = field(default_factory=threading.Event)
    respuesta: dict | None = None


class _Captura:
    """La misma hebra abre, lee y libera la cámara; comparte una sola imagen."""

    def __init__(
        self, dispositivo: int, calidad: str, fps: int, *,
        calidad_fuente: str | None = None, fps_fuente: int | None = None,
    ):
        self._dispositivo = dispositivo
        self._calidad = calidad
        self._fps = fps
        self._calidad_fuente = calidad if calidad_fuente is None else calidad_fuente
        self._fps_fuente = fps if fps_fuente is None else fps_fuente
        self._revision = 0
        self._detener = threading.Event()
        self._lock = threading.Lock()
        self._ultimo: bytes | None = None
        self.error: str | None = None
        self._hilo = threading.Thread(target=self._ejecutar, daemon=True)
        self._hilo.start()

    def viva(self) -> bool:
        return self._hilo.is_alive()

    def detener(self) -> None:
        self._detener.set()

    def ajustar(self, calidad: str, fps: int) -> None:
        with self._lock:
            if (calidad, fps) == (self._calidad, self._fps):
                return
            self._calidad = calidad
            self._fps = fps
            self._revision += 1
            self._ultimo = None

    def tomar_fotograma(self) -> bytes | None:
        with self._lock:
            imagen, self._ultimo = self._ultimo, None
            return imagen

    def _configurar(self, camara):
        """Elige un formato por sus fotogramas reales, aunque el driver ignore set()."""
        # Los perfiles existentes conservan su adquisición de 960×540 y se
        # reducen después; no todos los drivers aceptan tamaños de salida bajos.
        candidatos = ((960, 540),)
        if self._calidad_fuente == "maxima":
            candidatos = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720), (960, 540), (640, 480))
            try:
                camara.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            except cv2.error:
                pass

        def formato(dimensiones):
            for propiedad, valor in (
                (cv2.CAP_PROP_FRAME_WIDTH, dimensiones[0]),
                (cv2.CAP_PROP_FRAME_HEIGHT, dimensiones[1]),
                (cv2.CAP_PROP_FPS, self._fps_fuente),
            ):
                try:
                    camara.set(propiedad, valor)
                except cv2.error:
                    pass

        mejor = None
        mejor_area = 0
        ultimo = None
        for dimensiones in candidatos:
            if self._detener.is_set():
                return None
            formato(dimensiones)
            ultimo = dimensiones
            try:
                ok, imagen = camara.read()
            except cv2.error:
                continue
            if not ok or imagen is None or imagen.size == 0:
                continue
            real_alto, real_ancho = imagen.shape[:2]
            area = real_ancho * real_alto
            if area > mejor_area:
                mejor, mejor_area = dimensiones, area
            if real_ancho >= dimensiones[0] and real_alto >= dimensiones[1]:
                if mejor_area == area:
                    return imagen
                break

        if mejor is None or self._detener.is_set():
            return None
        if mejor != ultimo:
            formato(mejor)
        ok, imagen = camara.read()
        return imagen if ok and imagen is not None and imagen.size else None

    def _ejecutar(self) -> None:
        from calidad import MAX_JPEG

        camara = None
        try:
            if self._detener.is_set():
                return
            camara = cv2.VideoCapture(self._dispositivo, cv2.CAP_DSHOW)
            if not camara.isOpened() and not self._detener.is_set():
                camara.release()
                camara = cv2.VideoCapture(self._dispositivo)
            if self._detener.is_set():
                return
            if not camara.isOpened():
                self.error = "Windows could not open the camera. Check the device and its permissions."
                return

            imagen = self._configurar(camara)
            if imagen is None:
                if not self._detener.is_set():
                    self.error = "The camera could not provide a supported video format."
                return
            while not self._detener.is_set():
                inicio = time.monotonic()
                with self._lock:
                    calidad, fps, revision = self._calidad, self._fps, self._revision

                if imagen is None:
                    ok, imagen = camara.read()
                else:
                    ok = True
                if self._detener.is_set():
                    return
                if not ok or imagen is None:
                    self.error = "The camera stopped delivering frames."
                    return

                ancho, alto, nivel = _CALIDADES[calidad]
                alto_real, ancho_real = imagen.shape[:2]
                escala = min(1, ancho / ancho_real, alto / alto_real)
                if escala < 1:
                    imagen = cv2.resize(
                        imagen, (max(1, int(ancho_real * escala)), max(1, int(alto_real * escala))),
                        interpolation=cv2.INTER_AREA,
                    )

                ok, jpeg = cv2.imencode(".jpg", imagen, [cv2.IMWRITE_JPEG_QUALITY, nivel])
                if not ok:
                    self.error = "Could not prepare the camera image."
                    return
                datos = jpeg.tobytes()
                if len(datos) > MAX_JPEG:
                    self.error = "The encoded camera frame is too large. Select a lower quality."
                    return
                with self._lock:
                    if revision == self._revision and not self._detener.is_set():
                        self._ultimo = datos
                imagen = None
                self._detener.wait(max(0, 1 / fps - (time.monotonic() - inicio)))
        except (cv2.error, OSError):
            self.error = "The camera is unavailable."
        finally:
            if camara is not None:
                camara.release()


class _Anfitrion:
    def __init__(self, raiz: tk.Tk):
        self.raiz = raiz
        self.acceso = Acceso(raiz)
        self.bandeja = None
        self.eventos: SimpleQueue = SimpleQueue()
        self.generacion = 0
        self.servidor: Servidor | None = None
        self.anuncio: AnuncioLAN | None = None
        self.captura: _Captura | None = None
        self.captura_cerrando: _Captura | None = None
        self.autorizada = False
        self.cancelacion_activa: threading.Event | None = None
        self.en_vivo = False
        self.salir = False
        self._minimizada_en_bandeja = False
        self.calidad_actual = "maxima"
        self.calidad_maxima = "maxima"
        self.fps_actual = FPS_MAXIMOS
        self.fps_maximos = FPS_MAXIMOS
        self.calidad_cliente = "maxima"
        self.fps_cliente = FPS_MAXIMOS
        self.pausa_local = False
        self.pausa_remota = False
        self.permite_control = True
        self.indice_camara = 0
        self.foto: ImageTk.PhotoImage | None = None
        self.fotograma_recibido = False
        self.ultima_comprobacion = 0.0
        self.limite_fotograma: float | None = None

        direcciones = _direcciones_locales()
        self.ip = tk.StringVar(value=direcciones[0] if len(direcciones) == 1 else "")
        self.puerto = tk.StringVar(value="8443")
        self.camara = tk.StringVar(value="0")
        self.calidad = tk.StringVar(value=ETIQUETAS[self.calidad_maxima])
        self.fps = tk.StringVar(value=str(self.fps_maximos))
        self.ajustes_remotos = tk.BooleanVar(value=True)
        self.estado = tk.StringVar(value="Camera off")

        self._construir(direcciones)
        raiz.protocol("WM_DELETE_WINDOW", self._ocultar)
        raiz.bind("<Escape>", lambda _evento: self._dejar_de_compartir())
        raiz.bind("<Unmap>", self._al_ocultar)
        raiz.after(35, self._bucle)

    def _construir(self, direcciones: list[str]) -> None:
        self.raiz.title(f"LAN Camera · Share · v{__version__}")
        self.raiz.minsize(660, 670)
        self.raiz.geometry("720x750")
        self.raiz.configure(background="#f0f4fa")

        estilo = ttk.Style(self.raiz)
        estilo.configure("Host.TFrame", background="#f0f4fa")
        estilo.configure("Host.TLabel", background="#f0f4fa", foreground="#1a2940")
        estilo.configure("Titulo.Host.TLabel", font=("Segoe UI", 20, "bold"))
        estilo.configure("Host.TCheckbutton", background="#f0f4fa")

        panel = ttk.Frame(self.raiz, padding=22, style="Host.TFrame")
        panel.pack(fill="both", expand=True)
        cabecera = ttk.Frame(panel, style="Host.TFrame")
        cabecera.pack(fill="x")
        ttk.Label(cabecera, text="Share camera", style="Titulo.Host.TLabel").pack(side="left")
        ttk.Button(cabecera, text="Change PIN", command=self.acceso.cambiar).pack(side="right")
        self.indicador = tk.Label(
            panel, textvariable=self.estado, anchor="w", padx=10, pady=8,
            background="#e0e8f5", foreground="#1a2940", font=("Segoe UI", 11, "bold"),
        )
        self.indicador.pack(fill="x", pady=(8, 12))

        ajustes = ttk.Frame(panel, style="Host.TFrame")
        ajustes.pack(fill="x")
        ajustes.columnconfigure(1, weight=1)

        def campo(fila, titulo, control):
            ttk.Label(ajustes, text=titulo, style="Host.TLabel").grid(
                row=fila, column=0, sticky="w", padx=(0, 12), pady=3,
            )
            control.grid(row=fila, column=1, sticky="ew", pady=3)
            return control

        self.campos = [
            (campo(0, "This device's IPv4 address", ttk.Combobox(ajustes, textvariable=self.ip, values=direcciones)), "normal"),
            (campo(1, "Port", ttk.Entry(ajustes, textvariable=self.puerto)), "normal"),
            (campo(2, "Camera index", ttk.Spinbox(ajustes, textvariable=self.camara, from_=0, to=15)), "normal"),
            (campo(3, "Maximum quality", ttk.Combobox(
                ajustes, textvariable=self.calidad, values=tuple(_ETIQUETAS_CALIDAD), state="readonly",
            )), "readonly"),
            (campo(4, "Maximum frame rate (FPS)", ttk.Spinbox(ajustes, textvariable=self.fps, from_=1, to=FPS_MAXIMOS)), "normal"),
        ]
        control = ttk.Checkbutton(
            ajustes, variable=self.ajustes_remotos, style="Host.TCheckbutton",
            text="Allow the viewer to pause and adjust quality and frame rate",
        )
        control.grid(row=5, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.campos.append((control, "normal"))

        ttk.Label(
            panel, text="Devices on this LAN can connect while sharing is enabled.",
            style="Host.TLabel", wraplength=570,
        ).pack(anchor="w", pady=(8, 0))

        botones = ttk.Frame(panel, style="Host.TFrame")
        botones.pack(fill="x", pady=(10, 8))
        self.habilitar = ttk.Button(
            botones, text="Enable LAN sharing",
            command=self._habilitar,
        )
        self.habilitar.pack(side="left")
        self.pausar = ttk.Button(
            botones, text="Pause camera", state="disabled",
            command=self._alternar_pausa,
        )
        self.pausar.pack(side="left", padx=6)
        self.detener = ttk.Button(
            botones, text="Close connection", state="disabled",
            command=self._cerrar_conexion,
        )
        self.detener.pack(side="left")
        ttk.Button(
            botones, text="Minimize to tray",
            command=self._minimizar_a_bandeja,
        ).pack(side="right")

        self.area_previa = tk.Frame(panel, bg="#203047")
        self.area_previa.pack(fill="both", expand=True)
        self.previa = tk.Label(
            self.area_previa, text="Preview · camera off",
            bg="#203047", fg="white", font=("Segoe UI", 11),
        )
        self.previa.place(relx=.5, rely=.5, anchor="center")

    def _habilitar(self) -> None:
        if self.servidor is not None:
            return
        if not self._puede_compartir():
            messagebox.showerror("LAN Camera", "Open this window from the unlocked local desktop.")
            return
        try:
            ip = str(ipaddress.IPv4Address(self.ip.get().strip()))
            puerto = int(self.puerto.get())
            self.indice_camara = int(self.camara.get())
            self.fps_maximos = int(self.fps.get())
            self.calidad_maxima = _ETIQUETAS_CALIDAD[self.calidad.get()]
            if not (1 <= puerto <= 65535 and 0 <= self.indice_camara <= 15 and 1 <= self.fps_maximos <= FPS_MAXIMOS):
                raise ValueError
        except (ValueError, KeyError):
            messagebox.showerror("LAN Camera", "Check the IPv4 address, port, camera index, quality, and frame rate.")
            return

        self.permite_control = self.ajustes_remotos.get()
        self.generacion += 1
        generacion = self.generacion
        try:
            servidor = Servidor(
                ip, puerto,
                lambda ip_visora, cancelada, calidad, fps: self._solicitar(
                    generacion, ip_visora, cancelada, calidad, fps,
                ),
                lambda pausa, calidad, fps: self._control(generacion, pausa, calidad, fps),
                lambda: self.eventos.put(("terminar", generacion, None)),
                al_cerrar=lambda: self.eventos.put(("salir_remoto", generacion, None)),
            )
            servidor.iniciar()
        except ErrorConexion as error:
            messagebox.showerror("LAN Camera", str(error))
            return
        except OSError as error:
            codigo_error = getattr(error, "winerror", None) or error.errno
            if error.errno == errno.EADDRINUSE or codigo_error == 10048:
                mensaje = (
                    f"Port {puerto} is already in use. If another version of LAN Camera is open, "
                    "choose Exit from its tray icon. You can also use a different port on both devices."
                )
            else:
                mensaje = f"Could not listen on port {puerto}."
                if codigo_error is not None:
                    mensaje += f" System error {codigo_error}."
            messagebox.showerror("LAN Camera", mensaje)
            return

        self.servidor = servidor
        anuncio = AnuncioLAN(ip, puerto)
        try:
            anuncio.iniciar()
        except OSError:
            anuncio.cerrar()
        else:
            self.anuncio = anuncio
        self.calidad_actual = self.calidad_maxima
        self.fps_actual = self.fps_maximos
        self._refrescar_captura()
        self._mostrar_espera()
        self._botones()
        if self.bandeja is not None:
            self.bandeja.update_menu()

    def _mostrar_espera(self) -> None:
        if self.anuncio is None:
            conexion = "Ready to connect by IP address and port"
        else:
            conexion = "Available on the LAN"

        if self.fotograma_recibido:
            actividad = "camera on" if self._minimizada_en_bandeja else "local preview"
            self._estado(f"{conexion} · {actividad}", True)
        elif self.captura is not None:
            self._estado(f"{conexion} · opening camera", True)
        elif self.pausa_local:
            self._estado(f"{conexion} · camera paused")
        else:
            self._estado(f"{conexion} · camera off")

    def _solicitar(
        self, generacion: int, _ip: str, cancelada: threading.Event,
        calidad_maxima: str = "maxima", fps_maximos: int = FPS_MAXIMOS,
    ) -> bool:
        inicio = _InicioSesion(cancelada, time.monotonic() + _TIEMPO_EVENTO, calidad_maxima, fps_maximos)
        self.eventos.put(("iniciar", generacion, inicio))
        while not inicio.respondida.wait(.1):
            if cancelada.is_set() or time.monotonic() >= inicio.vence:
                return False
        return inicio.aceptada and not cancelada.is_set()

    def _control(self, generacion: int, pausa: bool, calidad: str, fps: int) -> dict:
        solicitud = _Control(pausa, calidad, fps, time.monotonic() + _TIEMPO_EVENTO)
        self.eventos.put(("control", generacion, solicitud))
        if not solicitud.respondido.wait(_TIEMPO_EVENTO) or solicitud.respuesta is None:
            raise ErrorConexion("The host could not apply the requested settings.")
        return solicitud.respuesta

    def _iniciar_sesion(self, inicio: _InicioSesion) -> None:
        if (
            self.servidor is not None
            and not self.autorizada
            and not inicio.cancelada.is_set()
            and self._puede_capturar()
            and time.monotonic() < inicio.vence
        ):
            inicio.aceptada = True
            self.autorizada = True
            self.cancelacion_activa = inicio.cancelada
            self.calidad_cliente = inicio.calidad_maxima
            self.fps_cliente = inicio.fps_maximos
            self.calidad_actual = limitar_calidad(self.calidad_maxima, self.calidad_cliente)
            self.fps_actual = min(self.fps_maximos, self.fps_cliente)
            self._refrescar_captura()
            if self.pausa_local:
                self._estado("Session paused · camera off")
            else:
                self._estado("Viewer connected · starting stream", True)
        inicio.respondida.set()

    def _aplicar_control(self, solicitud: _Control) -> None:
        if not self.autorizada or time.monotonic() >= solicitud.vence:
            solicitud.respondido.set()
            return
        if not self._puede_capturar():
            self._dejar_de_compartir("Session ended when the local desktop became unavailable")
            solicitud.respondido.set()
            return

        if self.permite_control:
            self.pausa_remota = solicitud.pausa
            if solicitud.calidad in _CALIDADES:
                limite = limitar_calidad(self.calidad_maxima, self.calidad_cliente)
                self.calidad_actual = limitar_calidad(solicitud.calidad, limite)
            self.fps_actual = max(1, min(solicitud.fps, self.fps_maximos, self.fps_cliente))
            self._refrescar_captura()

        solicitud.respuesta = {
            "pausa": self._en_pausa(), "calidad": self.calidad_actual, "fps": self.fps_actual,
        }
        solicitud.respondido.set()

    def _alternar_pausa(self) -> None:
        if self.servidor is not None:
            self.pausa_local = not self.pausa_local
            self._refrescar_captura()
            self._botones()

    def _en_pausa(self) -> bool:
        return self.pausa_local or self.pausa_remota

    def _refrescar_captura(self) -> None:
        if self.servidor is None:
            return
        if self._en_pausa():
            if self.captura is not None:
                self._detener_captura()
            if self.autorizada:
                self._estado("Session paused · camera off")
            else:
                self._mostrar_espera()
        elif self.captura is not None:
            self.captura.ajustar(self.calidad_actual, self.fps_actual)
        elif self.captura_cerrando is None or not self.captura_cerrando.viva():
            if not self._puede_capturar():
                self._suspender_captura("Local desktop unavailable · camera off")
                return
            self.captura_cerrando = None
            self.captura = _Captura(
                self.indice_camara, self.calidad_actual, self.fps_actual,
                calidad_fuente=self.calidad_maxima, fps_fuente=self.fps_maximos,
            )
            self.limite_fotograma = time.monotonic() + 10
            if self.autorizada:
                self._estado("Opening camera for the viewer", True)
            else:
                self._mostrar_espera()

    def _detener_captura(self) -> None:
        if self.captura is not None:
            self.captura.detener()
            self.captura_cerrando = self.captura
            self.captura = None
        if self.servidor is not None and self.autorizada:
            self.servidor.publicar(None)
        self.limite_fotograma = None
        self.foto = None
        self.fotograma_recibido = False
        self.previa.configure(image="", text="Preview · camera off")

    def _sesion_terminada(self) -> None:
        if not self.autorizada:
            return
        self.autorizada = False
        self.cancelacion_activa = None
        self.pausa_remota = False
        self.calidad_cliente = "maxima"
        self.fps_cliente = FPS_MAXIMOS
        self.calidad_actual = self.calidad_maxima
        self.fps_actual = self.fps_maximos
        self._refrescar_captura()
        self._mostrar_espera()

    def _cerrar_conexion(self) -> None:
        self._dejar_de_compartir(f"Connection closed · port {self.puerto.get()} released")

    def _dejar_de_compartir(self, estado: str = "Camera off") -> None:
        self.generacion += 1
        anuncio, self.anuncio = self.anuncio, None
        if anuncio is not None:
            anuncio.cerrar()
        servidor, self.servidor = self.servidor, None
        if servidor is not None:
            servidor.cerrar()
        self._detener_captura()
        self.autorizada = False
        self.cancelacion_activa = None
        self.pausa_local = False
        self.pausa_remota = False
        self._estado(estado)
        self._botones()
        if servidor is not None and self.bandeja is not None:
            self.bandeja.update_menu()

    def _estado(self, texto: str, activo: bool = False) -> None:
        if self.estado.get() == texto and self.en_vivo == activo:
            return
        self.estado.set(texto)
        self.indicador.configure(
            bg="#9f2f3a" if activo else "#e0e8f5",
            fg="white" if activo else "#1a2940",
        )
        if self.bandeja is not None and self.en_vivo != activo:
            self.bandeja.icon = _icono(activo)
        self.en_vivo = activo

    def _botones(self) -> None:
        preparado = self.servidor is not None
        for campo, normal in self.campos:
            campo.configure(state="disabled" if preparado else normal)
        self.habilitar.configure(state="disabled" if preparado else "normal")
        self.detener.configure(state="normal" if preparado else "disabled")
        self.pausar.configure(
            state="normal" if preparado else "disabled",
            text="Resume camera" if self.pausa_local else "Pause camera",
        )

    def _puede_compartir(self) -> bool:
        return self._ventana_visible() and _escritorio_disponible()

    def _puede_capturar(self) -> bool:
        return (self._minimizada_en_bandeja or self._ventana_visible()) and _escritorio_disponible()

    def _ventana_visible(self) -> bool:
        return self.raiz.state() in ("normal", "zoomed")

    def _al_ocultar(self, evento) -> None:
        if evento.widget is self.raiz and self.raiz.state() == "iconic":
            self._minimizar_a_bandeja()

    def _suspender_si_oculta(self) -> None:
        self._suspender_captura("Window closed · camera off")

    def _suspender_captura(self, estado: str) -> None:
        if self.servidor is None:
            return
        if self.autorizada:
            self._dejar_de_compartir(estado)
            return

        # Keep the camera paused until the local user resumes it.
        if not self.pausa_local:
            self.pausa_local = True
            self._detener_captura()
            self._botones()
        self._mostrar_espera()

    def _ocultar(self) -> None:
        self._minimizada_en_bandeja = False
        self._suspender_si_oculta()
        self.raiz.withdraw()

    def _minimizar_a_bandeja(self) -> None:
        self._minimizada_en_bandeja = True
        self.raiz.withdraw()
        if self.servidor is not None and not self.autorizada:
            self._mostrar_espera()

    def _abrir(self) -> None:
        self.raiz.deiconify()
        self._minimizada_en_bandeja = False
        self.raiz.lift()

    def _salir(self) -> None:
        self.salir = True
        self._dejar_de_compartir()
        if self.bandeja is not None:
            self.bandeja.stop()
        self.raiz.destroy()

    def _mostrar_fotograma(self) -> None:
        if self.servidor is None or self.captura is None:
            return
        if not self._puede_capturar():
            self._suspender_captura("Local desktop unavailable · camera off")
            return
        if self.autorizada and (self.cancelacion_activa is None or self.cancelacion_activa.is_set()):
            self._sesion_terminada()
            return
        if self.captura.error:
            self._dejar_de_compartir(self.captura.error)
            return

        jpeg = self.captura.tomar_fotograma()
        if jpeg is None:
            if self.limite_fotograma is not None and time.monotonic() >= self.limite_fotograma:
                self._dejar_de_compartir("The camera did not respond in time.")
            return

        self.limite_fotograma = time.monotonic() + 10
        self.fotograma_recibido = True
        if self._ventana_visible():
            with Image.open(BytesIO(jpeg)) as cuadro:
                espacio = (max(1, self.area_previa.winfo_width() - 8), max(1, self.area_previa.winfo_height() - 8))
                cuadro.thumbnail(espacio, Image.Resampling.BILINEAR)
                self.foto = ImageTk.PhotoImage(cuadro)
            self.previa.configure(image=self.foto, text="")
        if self.autorizada:
            self.servidor.publicar(jpeg)
            self._estado("Sharing live video", True)
        else:
            self._mostrar_espera()

    def _bucle(self) -> None:
        for _ in range(20):
            try:
                accion, generacion, datos = self.eventos.get_nowait()
            except Empty:
                break

            if accion == "abrir":
                self.acceso.solicitar(self._abrir, "Open")
            elif accion == "salir":
                self.acceso.solicitar(self._salir, "Exit")
            elif generacion != self.generacion or self.servidor is None:
                if accion == "iniciar":
                    datos.respondida.set()
                elif accion == "control":
                    datos.respondido.set()
            elif accion == "iniciar":
                self._iniciar_sesion(datos)
            elif accion == "control":
                self._aplicar_control(datos)
            elif accion == "salir_remoto":
                self._salir()
                return
            elif accion == "terminar":
                self._sesion_terminada()
            elif accion == "cerrar_conexion":
                self.acceso.solicitar(self._cerrar_conexion, "Close connection")

        ahora = time.monotonic()
        if self.servidor is not None and ahora - self.ultima_comprobacion >= .35:
            self.ultima_comprobacion = ahora
            if not _escritorio_disponible():
                self._suspender_captura("Desktop locked · camera off")
            elif not self._minimizada_en_bandeja and not self._ventana_visible() and (
                self.autorizada or not self.pausa_local
            ):
                self._suspender_si_oculta()

        if self.servidor is not None and not self._en_pausa():
            self._refrescar_captura()
            self._mostrar_fotograma()

        if not self.salir:
            self.raiz.after(35, self._bucle)


def ejecutar() -> None:
    import pystray

    raiz = tk.Tk()
    raiz.iconphoto(True, ImageTk.PhotoImage(_icono(False), master=raiz))
    anfitrion = _Anfitrion(raiz)
    anfitrion.bandeja = pystray.Icon(
        "CamaraLAN", _icono(False), __version__,
        pystray.Menu(
            pystray.MenuItem("Open", lambda *_: anfitrion.eventos.put(("abrir", None, None)), default=True),
            pystray.MenuItem(
                "Close connection",
                lambda *_: anfitrion.eventos.put(("cerrar_conexion", anfitrion.generacion, None)),
                enabled=lambda _: anfitrion.servidor is not None,
            ),
            pystray.MenuItem("Exit", lambda *_: anfitrion.eventos.put(("salir", None, None))),
        ),
    )
    try:
        anfitrion.bandeja.run_detached()
        raiz.mainloop()
    finally:
        if anfitrion.anuncio is not None:
            anfitrion.anuncio.cerrar()
        if anfitrion.servidor is not None:
            anfitrion.servidor.cerrar()
        if anfitrion.captura is not None:
            anfitrion.captura.detener()
        anfitrion.bandeja.stop()
