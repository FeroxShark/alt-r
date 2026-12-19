# AltR

Seleccioná texto en cualquier programa (navegador, PDF, editor, Discord...), apretá **Ctrl+Alt+R** y una voz natural te lo lee con una cápsula flotante que marca la palabra que suena. Apretá **Ctrl+Alt+S** para cortar. Vive como un ícono en la bandeja del sistema.

Funciona en **Windows 10/11** y en **Linux con Hyprland**. GNOME, KDE y X11 todavía no andan.

![El overlay mientras lee](docs/overlay.png)

- Gratis y sin cuenta ni clave: usa por defecto las voces neuronales de Microsoft Edge (requiere internet).
- También funciona con **OpenAI** (o cualquier API compatible, local o remota) y con motores locales sin internet como **Piper**.
- Todo se ajusta desde la ventana de Configuración o en un solo archivo `config.toml`.

---

## Instalación

### Windows (10/11)

Abrí **PowerShell** (sin permisos de administrador) y pegá:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; irm https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.ps1 | iex
```

Para que también arranque con Windows:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; & ([scriptblock]::Create((irm https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.ps1))) -Autostart
```

Descarga `AltR.exe` en `%LOCALAPPDATA%\AltR`, crea el acceso directo en el menú Inicio y lo arranca. Si preferís bajarlo a mano, está en [Releases](https://github.com/FeroxShark/alt-r/releases/latest).

> **Aviso de SmartScreen:** el `.exe` no está firmado digitalmente. Si Windows muestra "Windows protegió su PC", tocá **Más información -> Ejecutar de todas formas**. También podés instalar desde el código fuente con Python 3.11 o más nuevo: `git clone https://github.com/FeroxShark/alt-r && cd alt-r && .\install.ps1 -Autostart`.

### Linux (Hyprland)

En Arch / CachyOS, instalá primero las dependencias del sistema (PySide6 tiene que ser el de la distro para que cargue `layer-shell-qt`):

```bash
sudo pacman -S --needed python pyside6 layer-shell-qt mpv wl-clipboard
```

Después corré el instalador (sin root):

```bash
curl -fsSL https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.sh | bash
```

Opciones útiles con `curl | bash` (se pueden combinar):

```bash
curl -fsSL https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.sh | bash -s -- --autostart --piper
```

- `--autostart`: arranca AltR al iniciar sesión.
- `--piper`: instala Piper en un entorno propio, baja la voz argentina `es_AR-daniela-high` (verificada por SHA-256) y la deja configurada para leer sin internet.
- `--version vX.Y.Z`: instala esa versión en vez de la última.

Desde el código fuente:

```bash
git clone https://github.com/FeroxShark/alt-r
cd alt-r
./install.sh --autostart
```

Instala el entorno en `~/.local/share/altr`, el comando `~/.local/bin/altr` y la entrada de menú con su ícono. GNOME, KDE y X11 todavía no andan (fuera de Hyprland podés probar `--say`, `--check` o `--demo-overlay`).

---

## Primer uso y atajos

| Atajo (por defecto) | Qué hace |
|---|---|
| **Ctrl+Alt+R** | Lee el texto seleccionado (si no hay selección, lee el portapapeles). |
| **Ctrl+Alt+S** | Corta la lectura. |

En Windows no se usa `Alt+R` de fábrica porque la NVIDIA App lo reserva para su overlay.

Clic derecho en el ícono de la bandeja: **Detener lectura**, **Leer el portapapeles**, **Configuración...**, **Abrir config.toml**, **Recargar configuración**, **Abrir registro (log)**, **Iniciar con Windows / la sesión** y **Salir**. Clic izquierdo detiene la lectura. El ícono se pone verde mientras lee.

Cómo se captura el texto:

- **Linux (Hyprland):** lee la selección primaria de Wayland con `wl-paste`. No toca tu portapapeles y recuerda la última selección aunque hagas clic en otro lado. Si está vacía y `clipboard_fallback = true`, lee el portapapeles.
- **Windows:** simula `Ctrl+C` en la ventana activa, lee lo copiado y devuelve el portapapeles como estaba (sólo texto; una imagen copiada se pierde). En terminales (`WindowsTerminal.exe`, `cmd.exe`, `powershell.exe`...) no manda `Ctrl+C`: copiá el texto a mano y apretá el atajo.

---

## El overlay de lectura

Mientras AltR lee aparece una cápsula flotante sin foco ni bordes: muestra el texto con la **palabra que suena resaltada en verde**, una onda que avanza con el audio, el tiempo (`0:08 / 0:14`), pausa/seguir a la izquierda y **X** para cortar a la derecha.

- Hacé clic en la onda (o arrastrala) para saltar a otro punto, o clic en una palabra para seguir desde ahí.
- Se arrastra desde la manija superior o desde el texto y recuerda la posición por monitor (`pos.json` junto al `config.toml`). Doble clic en la manija vuelve al lugar de `position`.
- No roba foco ni bloquea los clics fuera de la cápsula.
- `enabled = false` en `[overlay]` lo apaga sin afectar la lectura.

La sincronía palabra por palabra depende del motor:

| Motor | De dónde salen las marcas | Precisión medida |
|---|---|---|
| **`edge` (por defecto)** | El servicio de Edge devuelve el tiempo de cada palabra | ~44 ms |
| `command` con `wav` (Piper) | Se estiman de la energía del audio | Mediana ~0,1 s |
| `openai` / `command` con `mp3` | Se estiman del mp3 sin decodificar | Mediana ~0,17 s |

---

## Configuración

### La ventana

Clic derecho en el ícono -> **Configuración...** (o `altr --settings` en Linux, `AltR.exe --settings` en Windows).

![Ventana de Configuración](docs/settings.png)

- **Atajos:** se cambian apretando la combinación nueva y avisa si ya está ocupada.
- **Voz:** motor, lista de voces filtrable, velocidad, volumen y **Probar voz**.
- **Modelo / API:** dirección, modelo y clave de una API compatible con OpenAI. La clave nunca se escribe en `config.toml`: se guarda en el **Administrador de credenciales** en Windows y en el **llavero del sistema** (`keyring`) en Linux.
- **Overlay:** activar, posición, monitor, opacidad, tamaño de letra y vista previa.
- **General:** inicio automático, avisos, versión instalada, buscar actualizaciones y abrir `config.toml`.

*Guardar y aplicar* escribe el `config.toml` conservando sus comentarios y recarga AltR al instante.

### El archivo `config.toml`

- **Windows:** `%APPDATA%\AltR\config.toml`
- **Linux:** `~/.config/altr/config.toml` (o `$XDG_CONFIG_HOME/altr/config.toml`)

Se crea solo la primera vez con comentarios. Podés consultarlo con `altr --config-path` (o `AltR.exe --config-path`).

#### `[general]`

| Campo | Por defecto | Qué es |
|---|---|---|
| `hotkey` | `"ctrl+alt+r"` | Atajo para leer (`alt`, `ctrl`, `shift`, `win` + tecla). |
| `stop_hotkey` | `"ctrl+alt+s"` | Atajo para cortar (`""` = ninguno). |
| `clipboard_fallback` | `true` | Si no hay selección, leer el portapapeles. |
| `restore_clipboard` | `true` | **Sólo Windows.** Restaura el portapapeles tras copiar con `Ctrl+C`. |
| `clipboard_only_apps` | terminales | **Sólo Windows.** Programas donde no manda `Ctrl+C` y lee el portapapeles directo. |
| `notifications` | `true` | Avisos de la bandeja cuando algo falla. |
| `check_updates` | `true` | Mira GitHub una vez por día al arrancar y avisa si hay versión nueva (no instala solo). |

#### `[overlay]`

| Campo | Por defecto | Qué es |
|---|---|---|
| `enabled` | `true` | `false` apaga el overlay. |
| `position` | `"top-center"` | `"top-center"`, `"top-left"`, `"top-right"`, `"bottom-center"`, `"bottom-left"` o `"bottom-right"`. |
| `monitor` | `"active"` | `"active"` (el del mouse en Windows, el enfocado en Hyprland), `"primary"` o un número (`"1"`, `"2"`...). |
| `opacity` | `0.925` | Opacidad del fondo, 0.3 a 1.0. |
| `font_size` | `16` | Tamaño de letra en píxeles, 12 a 28. |

#### `[text]` y `[tts]`

- `[text]`: `max_chars` (`20000`), `strip_markdown` (`true`), `read_urls` (`false`).
- `[tts]`: `provider` (`"edge"`, `"openai"` o `"command"`), `speed` (`1.0`, de 0.25 a 4.0), `volume` (`100`, de 0 a 100).

#### Motor `edge`

```toml
[tts]
provider = "edge"
speed = 1.15

[edge]
voice = "es-AR-ElenaNeural"
pitch = "+0Hz"
proxy = ""
```

Voces en español: `es-AR-ElenaNeural`, `es-AR-TomasNeural`, `es-ES-ElviraNeural`, `es-ES-AlvaroNeural`, `es-MX-DaliaNeural`, `es-MX-JorgeNeural`, `es-CO-SalomeNeural`, `es-US-PalomaNeural`. Multilingües: `en-US-AvaMultilingualNeural`, `en-US-AndrewMultilingualNeural`. Lista completa: `altr --list-voices es-` (o `AltR.exe --list-voices es-`).

#### Motor `openai` (OpenAI o API local compatible)

```toml
[tts]
provider = "openai"

[openai]
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini-tts"
voice = "coral"
api_key_env = "OPENAI_API_KEY"
instructions = "Hablá en español rioplatense, tranquilo y claro."
```

Guardá la clave desde **Configuración -> Modelo / API** o como variable de entorno:

- **Windows (PowerShell):** `setx OPENAI_API_KEY "sk-..."` (cerrá sesión y volvé a entrar).
- **Linux:** `export OPENAI_API_KEY="sk-..."` en tu entorno de sesión.

Para un servidor local compatible (`/v1/audio/speech`, como Kokoro-FastAPI o LocalAI), cambiá `base_url`, `model`, `voice` y dejá `api_key_env = ""`.

#### Motor `command` (Piper u otro programa local)

En Linux podés dejarlo configurado automáticamente con `./install.sh --piper`. A mano (ejemplo Linux / Windows):

```toml
[tts]
provider = "command"

[command]
args = ["/ruta/a/piper", "--model", "/ruta/a/es_AR-daniela-high.onnx",
        "--length_scale", "{length_scale}", "--output_file", "{output}"]
stdin = true
output_ext = "wav"
```

Marcadores disponibles: `{output}`, `{text}`, `{text_file}`, `{voice}`, `{speed}`, `{length_scale}` (`1 / speed`). En Windows usá barras normales (`C:/piper/piper.exe`).

#### `[lexicon]`

```toml
[lexicon]
github = "guitjab"
wifi = "uaifai"
```

---

## Línea de comandos

Usá `altr` en Linux o `AltR.exe` en Windows:

```text
altr                                             arranca la aplicación residente
altr --check                                     valida el config.toml
altr --say "Hola" [--out prueba.mp3]             lee un texto o guarda el audio y sale
altr --list-voices es-AR                         lista voces de Edge
altr --demo-overlay [--screenshot overlay.png]   prueba el overlay sin internet y sale
altr --settings [seccion] [--screenshot s.png]   abre Configuración (atajos, voz, api, overlay, general)
altr --config-path                               muestra la ruta del config.toml
altr --config otro.toml                          usa otro archivo de configuración
altr --install-autostart / --remove-autostart    activa o quita el inicio automático
altr --no-tray                                   corre sin ícono de bandeja ni overlay
altr --version                                   muestra la versión
```

---

## Actualizar

- **Desde la ventana:** Configuración -> *General* -> **Buscar actualizaciones** -> **Actualizar**.
  - En Windows abre `install.ps1` en un PowerShell aparte.
  - En Linux corre `install.sh` en segundo plano, guarda el registro en `~/.config/altr/update.log` y avisa con una notificación si falla.
  - Si estás corriendo AltR directo desde el código fuente sin instalar, no se actualiza solo: hacé `git pull` o corré el instalador.
- **A mano:** volvé a correr el comando de instalación de arriba. Si AltR estaba abierto, lo cierra, actualiza y lo vuelve a abrir. La configuración se conserva.

## Desinstalar

**Windows:**

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; & ([scriptblock]::Create((irm https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.ps1))) -Uninstall
```

Agregá `-Purge` para borrar también `%APPDATA%\AltR`.

**Linux:**

```bash
curl -fsSL https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.sh | bash -s -- --uninstall
```

Agregá `--purge` para borrar también `~/.config/altr`.

---

## Problemas comunes

### Linux (Hyprland)

- **No aparece el cartel (overlay):** falta `layer-shell-qt` o PySide6 se instaló desde pip en vez del paquete del sistema. Instalá ambos con tu distro (`sudo pacman -S --needed pyside6 layer-shell-qt`) y volvé a correr `install.sh`.
- **El atajo no hace nada:** otro programa o un bind de Hyprland ya lo usa. Mirá el aviso o `~/.config/altr/altr.log` y elegí otro atajo en Configuración o `config.toml`.
- **Sin sonido:** falta `mpv`. Instalalo (`sudo pacman -S --needed mpv`) y probá `altr --say "hola"`.
- **No captura la selección:** falta `wl-clipboard` (`wl-paste`).
- **Estoy en GNOME, KDE o X11:** todavía no están soportados; en Linux por ahora sólo funciona en Hyprland.

### Windows

- **`Alt+R` choca con NVIDIA:** el overlay de la NVIDIA App reserva `Alt+R`. Usá un atajo con `ctrl` (como `ctrl+alt+r`) o desactivá ese atajo en la NVIDIA App.
- **Con `alt+<letra>` en Firefox se abre la barra de menús:** cambiá a un atajo con `ctrl`.
- **Dice "No hay texto seleccionado" en un juego o programa elevado:** Windows no permite mandar `Ctrl+C` a ventanas con permisos de administrador. Copiá el texto a mano y apretá el atajo.
- **"Falta la variable de entorno...":** después de `setx`, cerrá sesión y volvé a entrar.
- **"Windows protegió su PC":** ver el aviso de SmartScreen en la sección de instalación.

### En ambos sistemas

- **Error de conexión o 403 con Edge:** el motor `edge` requiere internet; si Microsoft cambia el servicio, actualizá AltR (o usá `--piper` en Linux para leer sin internet).
- **Ver el registro:** `%APPDATA%\AltR\altr.log` en Windows o `~/.config/altr/altr.log` en Linux.

---

## Para desarrolladores

```bash
# Correr las pruebas (en Linux usar QT_QPA_PLATFORM=offscreen)
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -t . -v

# Probar síntesis real con Edge
ALTR_TEST_NETWORK=1 python -m unittest tests.test_providers
```

En Windows, `.\scripts\build-exe.ps1` arma `dist\AltR.exe`.

Para publicar una versión: subí el número en `altr/__init__.py` y creá un tag (`git tag v0.5.0 && git push --tags`). El workflow arma `AltR.exe` y sube `AltR.exe`, `install.ps1`, `install.sh` y `config.default.toml` al release.

## Licencia

[MIT](LICENSE).
