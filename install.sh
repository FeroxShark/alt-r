#!/usr/bin/env bash
# Instala, actualiza o desinstala AltR en Linux (sin root).
# Sirve directo o por tuberia: curl -fsSL https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.sh | bash
set -euo pipefail

altr_install_main() {
    local repo="${ALTR_REPO:-FeroxShark/alt-r}"
    local version="${ALTR_VERSION:-latest}"
    local version_explicit=0
    local autostart=0
    local with_piper=0
    local uninstall=0
    local purge=0
    local no_start=0

    if [[ -n "${ALTR_VERSION:-}" ]]; then
        version_explicit=1
    fi
    case "${ALTR_AUTOSTART:-}" in 1|true|yes|si|sí) autostart=1 ;; esac
    case "${ALTR_PIPER:-}" in 1|true|yes|si|sí) with_piper=1 ;; esac
    case "${ALTR_UNINSTALL:-}" in 1|true|yes|si|sí) uninstall=1 ;; esac
    case "${ALTR_PURGE:-}" in 1|true|yes|si|sí) purge=1; uninstall=1 ;; esac
    case "${ALTR_NO_START:-}" in 1|true|yes|si|sí) no_start=1 ;; esac

    altr_usage() {
        cat <<'EOF'
Uso: install.sh [opciones]

Opciones:
  --autostart          Iniciar AltR con la sesión.
  --piper              Instalar Piper en un entorno propio, bajar voz en español
                       y configurarlo como motor en config.toml.
  --version vX.Y.Z     Instalar esa versión desde GitHub en vez de la última.
  --repo OWNER/REPO    Repositorio de GitHub (por defecto: FeroxShark/alt-r).
  --uninstall          Quitar AltR (conserva la configuración).
  --purge              Quitar AltR y borrar también la configuración.
  --no-start           No abrir AltR al terminar.
  -h, --help           Mostrar esta ayuda.

Con curl | bash podés pasar opciones así:
  curl -fsSL https://raw.githubusercontent.com/FeroxShark/alt-r/main/install.sh | bash -s -- --autostart
EOF
    }

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --autostart) autostart=1 ;;
            --piper) with_piper=1 ;;
            --uninstall) uninstall=1 ;;
            --purge) purge=1; uninstall=1 ;;
            --no-start) no_start=1 ;;
            --version)
                if [[ $# -lt 2 ]]; then
                    echo "Error: --version necesita un valor (ej. v0.5.0)." >&2
                    return 2
                fi
                shift
                version="$1"
                version_explicit=1
                ;;
            --version=*)
                version="${1#--version=}"
                version_explicit=1
                ;;
            --repo)
                if [[ $# -lt 2 ]]; then
                    echo "Error: --repo necesita un valor (ej. FeroxShark/alt-r)." >&2
                    return 2
                fi
                shift
                repo="$1"
                ;;
            --repo=*)
                repo="${1#--repo=}"
                ;;
            -h|--help)
                altr_usage
                return 0
                ;;
            *)
                echo "Opción no reconocida: $1 (usá --help)." >&2
                return 2
                ;;
        esac
        shift
    done

    if [[ "$(id -u)" -eq 0 ]]; then
        echo "No corras este instalador con sudo ni como root; instala sólo en tu usuario." >&2
        return 1
    fi

    local data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
    local config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
    local runtime_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    local install_dir="$data_home/altr"
    local releases_dir="$install_dir/releases"
    local venv_link="$install_dir/venv"
    local piper_releases_dir="$install_dir/piper-releases"
    local piper_venv_link="$install_dir/piper-venv"
    local voices_dir="$install_dir/voices"
    local bin_dir="$HOME/.local/bin"
    local bin_link="$bin_dir/altr"
    local app_dir="$data_home/applications"
    local desktop_file="$app_dir/altr.desktop"
    local icon_dir="$data_home/icons/hicolor/scalable/apps"
    local icon_file="$icon_dir/altr.svg"
    local autostart_file="$config_home/autostart/altr.desktop"
    local user_config_dir="${ALTR_HOME:-$config_home/altr}"
    local config_toml="$user_config_dir/config.toml"
    local lock_file="$runtime_dir/altr.lock"

    altr_desktop_quote() {
        local s="$1"
        case "$s" in
            ""|*[[:space:]\"\'\\\>\<\~\|\&\;\$\*\?\(\)\#\`]*)
                s="${s//\\/\\\\}"
                s="${s//\"/\\\"}"
                s="${s//\$/\\\$}"
                s="${s//\`/\\\`}"
                printf '"%s"' "$s"
                ;;
            *)
                printf '%s' "$s"
                ;;
        esac
    }

    altr_find_running_pid() {
        [[ -f "$lock_file" ]] || return 1
        local pid=""
        if command -v python3 >/dev/null 2>&1; then
            pid="$(python3 - "$lock_file" <<'PY' 2>/dev/null || true
import fcntl, os, sys
path = sys.argv[1]
try:
    with open(path, "r+", encoding="utf-8") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.seek(0)
            txt = f.read().strip()
            if txt.isdigit():
                print(txt)
            sys.exit(0)
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
except OSError:
    pass
sys.exit(1)
PY
)"
        elif command -v flock >/dev/null 2>&1; then
            if ! flock -n "$lock_file" true 2>/dev/null; then
                pid="$(tr -cd '0-9' < "$lock_file" 2>/dev/null || true)"
            fi
        fi
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            printf '%s\n' "$pid"
            return 0
        fi
        return 1
    }

    altr_stop_running() {
        local pid=""
        if ! pid="$(altr_find_running_pid)"; then
            return 1
        fi
        kill -TERM "$pid" 2>/dev/null || true
        local i=0
        while [[ "$i" -lt 50 ]]; do
            if ! kill -0 "$pid" 2>/dev/null; then
                return 0
            fi
            sleep 0.1
            i=$((i + 1))
        done
        kill -KILL "$pid" 2>/dev/null || true
        sleep 0.1
        return 0
    }

    if [[ "$uninstall" -eq 1 ]]; then
        altr_stop_running || true
        rm -f "$bin_link" "$desktop_file" "$icon_file" "$autostart_file"
        if [[ -d "$install_dir" || -L "$install_dir" ]]; then
            rm -rf "$install_dir"
        fi
        if [[ "$purge" -eq 1 && ( -d "$user_config_dir" || -L "$user_config_dir" ) ]]; then
            rm -rf "$user_config_dir"
        fi
        echo "AltR desinstalado."
        if [[ "$purge" -eq 0 && -d "$user_config_dir" ]]; then
            echo "Tu configuración quedó en $user_config_dir (agregá --purge para borrarla)."
        fi
        return 0
    fi

    # --- Preflight: revisar dependencias del sistema ANTES de tocar nada ---
    local has_pacman=0
    if command -v pacman >/dev/null 2>&1; then
        has_pacman=1
    fi

    local -a missing_arch=()
    local -a missing_generic=()

    local py_ok=0
    if command -v python3 >/dev/null 2>&1; then
        if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            py_ok=1
        fi
    fi
    if [[ "$py_ok" -eq 0 ]]; then
        missing_arch+=(python)
        missing_generic+=("Python >= 3.11")
    elif [[ "$has_pacman" -eq 0 ]]; then
        if ! python3 -m venv --help >/dev/null 2>&1; then
            missing_generic+=("python3-venv")
        fi
    fi

    local pyside_ok=0
    if [[ "$has_pacman" -eq 1 ]]; then
        if pacman -T pyside6 >/dev/null 2>&1 && [[ "$py_ok" -eq 1 ]] && python3 -c 'import PySide6' >/dev/null 2>&1; then
            pyside_ok=1
        fi
    else
        if [[ "$py_ok" -eq 1 ]] && python3 -c 'import PySide6' >/dev/null 2>&1; then
            pyside_ok=1
        fi
    fi
    if [[ "$pyside_ok" -eq 0 ]]; then
        missing_arch+=(pyside6)
        missing_generic+=("PySide6 (paquete del sistema)")
    fi

    local layer_ok=0
    if [[ "$has_pacman" -eq 1 ]]; then
        if pacman -T layer-shell-qt >/dev/null 2>&1; then
            layer_ok=1
        fi
    else
        local qml_dir=""
        if [[ "$pyside_ok" -eq 1 ]]; then
            qml_dir="$(python3 -c 'from PySide6.QtCore import QLibraryInfo; print(QLibraryInfo.path(QLibraryInfo.LibraryPath.QmlImportsPath))' 2>/dev/null || true)"
        fi
        local cand
        for cand in \
            "${qml_dir:+$qml_dir/org/kde/layershell}" \
            /usr/lib/qt6/qml/org/kde/layershell \
            /usr/lib64/qt6/qml/org/kde/layershell \
            /usr/lib/*/qt6/qml/org/kde/layershell; do
            if [[ -n "$cand" && -d "$cand" ]]; then
                layer_ok=1
                break
            fi
        done
    fi
    if [[ "$layer_ok" -eq 0 ]]; then
        missing_arch+=(layer-shell-qt)
        missing_generic+=("layer-shell-qt")
    fi

    local mpv_ok=0
    if command -v mpv >/dev/null 2>&1; then
        if [[ "$has_pacman" -eq 0 ]] || pacman -T mpv >/dev/null 2>&1; then
            mpv_ok=1
        fi
    fi
    if [[ "$mpv_ok" -eq 0 ]]; then
        missing_arch+=(mpv)
        missing_generic+=("mpv")
    fi

    local wlclip_ok=0
    if command -v wl-paste >/dev/null 2>&1; then
        if [[ "$has_pacman" -eq 0 ]] || pacman -T wl-clipboard >/dev/null 2>&1; then
            wlclip_ok=1
        fi
    fi
    if [[ "$wlclip_ok" -eq 0 ]]; then
        missing_arch+=(wl-clipboard)
        missing_generic+=("wl-clipboard")
    fi

    if [[ "${#missing_generic[@]}" -gt 0 ]]; then
        if [[ "$has_pacman" -eq 1 ]]; then
            echo "Faltan paquetes del sistema para AltR:" >&2
            echo "  sudo pacman -S --needed ${missing_arch[*]}" >&2
            echo "Instalalos y volvé a correr este instalador." >&2
        else
            local joined=""
            local item
            for item in "${missing_generic[@]}"; do
                joined="${joined:+$joined, }$item"
            done
            echo "Faltan dependencias del sistema para AltR: $joined." >&2
            echo "Instalalas con el gestor de paquetes de tu distribución (PySide6 tiene que ser el del sistema) y volvé a correr este instalador." >&2
        fi
        return 1
    fi

    local on_hyprland=0
    if [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]]; then
        on_hyprland=1
    else
        echo "Aviso: no estás en una sesión de Hyprland. AltR en Linux por ahora sólo funciona ahí (igual podés probar --say, --check o --demo-overlay)." >&2
    fi

    # Detectar si corre junto a pyproject.toml
    local script_dir=""
    if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
        script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    fi

    local source_dir=""
    if [[ "$version_explicit" -eq 0 && -n "$script_dir" && -f "$script_dir/pyproject.toml" ]]; then
        source_dir="$script_dir"
    fi

    # Trabajo temporal con limpieza automática al fallar o salir (sin `local`:
    # en bash el trap EXIT corre fuera del ámbito de la función al fallar `set -e`).
    _ALTR_TMP_DIR=""
    _ALTR_NEW_VENV=""
    _ALTR_NEW_PIPER_VENV=""
    _ALTR_COMMITTED=0
    _ALTR_PIPER_COMMITTED=0

    altr_cleanup() {
        if [[ "${_ALTR_COMMITTED:-0}" -eq 0 && -n "${_ALTR_NEW_VENV:-}" && -e "${_ALTR_NEW_VENV:-}" ]]; then
            rm -rf "$_ALTR_NEW_VENV"
        fi
        if [[ "${_ALTR_PIPER_COMMITTED:-0}" -eq 0 && -n "${_ALTR_NEW_PIPER_VENV:-}" && -e "${_ALTR_NEW_PIPER_VENV:-}" ]]; then
            rm -rf "$_ALTR_NEW_PIPER_VENV"
        fi
        if [[ -n "${_ALTR_TMP_DIR:-}" && -d "${_ALTR_TMP_DIR:-}" ]]; then
            rm -rf "$_ALTR_TMP_DIR"
        fi
        unset _ALTR_TMP_DIR _ALTR_NEW_VENV _ALTR_NEW_PIPER_VENV _ALTR_COMMITTED _ALTR_PIPER_COMMITTED
    }
    trap altr_cleanup EXIT

    local tmp_dir=""
    local new_venv=""
    local new_piper_venv=""
    tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/altr-install-XXXXXX")"
    _ALTR_TMP_DIR="$tmp_dir"

    if [[ -z "$source_dir" ]]; then
        if ! command -v curl >/dev/null 2>&1; then
            echo "Falta curl para descargar AltR desde GitHub." >&2
            return 1
        fi
        if ! command -v tar >/dev/null 2>&1; then
            echo "Falta tar para descomprimir el código de AltR." >&2
            return 1
        fi
        local tag="$version"
        if [[ "$tag" == "latest" ]]; then
            echo "Consultando la última versión de $repo..."
            local api_json="$tmp_dir/release.json"
            if ! curl -fsSL -H "Accept: application/vnd.github+json" -H "User-Agent: AltR-Installer" \
                "https://api.github.com/repos/$repo/releases/latest" -o "$api_json"; then
                echo "No pude consultar el último release de $repo en GitHub." >&2
                return 1
            fi
            tag="$(python3 - "$api_json" <<'PY'
import json, sys
with open(sys.argv[1], "r", encoding="utf-8") as f:
    data = json.load(f)
tag = str(data.get("tag_name") or "").strip()
if not tag:
    sys.exit(1)
print(tag)
PY
)" || {
                echo "No pude leer la versión del último release de $repo." >&2
                return 1
            }
        fi
        local tar_url="https://github.com/$repo/archive/refs/tags/$tag.tar.gz"
        local tar_file="$tmp_dir/altr.tar.gz"
        echo "Descargando AltR $tag..."
        if ! curl -fsSL -H "User-Agent: AltR-Installer" "$tar_url" -o "$tar_file"; then
            echo "No pude descargar $tar_url." >&2
            return 1
        fi
        mkdir -p "$tmp_dir/src"
        tar -xzf "$tar_file" -C "$tmp_dir/src"
        local cand_toml=""
        cand_toml="$(find "$tmp_dir/src" -maxdepth 3 -name pyproject.toml -print -quit)"
        if [[ -z "$cand_toml" ]]; then
            echo "El archivo descargado no contiene pyproject.toml." >&2
            return 1
        fi
        source_dir="$(dirname "$cand_toml")"
    else
        echo "Instalando AltR desde el código local ($source_dir)..."
    fi

    # --- Construir el entorno nuevo ANTES de tocar la instalación actual ---
    mkdir -p "$releases_dir"
    local rel_id=""
    rel_id="$(date +%Y%m%d-%H%M%S)-$$"
    new_venv="$releases_dir/$rel_id"
    _ALTR_NEW_VENV="$new_venv"

    python3 -m venv --system-site-packages "$new_venv"
    local vpy="$new_venv/bin/python"

    # Leer dependencias de pyproject.toml excluyendo PySide6/shiboken6 (usan los del sistema)
    local -a py_deps=()
    local dep_line
    while IFS= read -r dep_line; do
        if [[ -n "$dep_line" ]]; then
            py_deps+=("$dep_line")
        fi
    done < <("$vpy" - "$source_dir/pyproject.toml" <<'PY'
import re, sys, tomllib
with open(sys.argv[1], "rb") as f:
    deps = tomllib.load(f).get("project", {}).get("dependencies", [])
for dep in deps:
    name = re.split(r"[<>=!~;\[\s]", dep, maxsplit=1)[0].strip().lower()
    if name.startswith("pyside6") or name.startswith("shiboken6"):
        continue
    print(dep)
PY
)

    if [[ "${#py_deps[@]}" -gt 0 ]]; then
        echo "Instalando dependencias de Python..."
        "$vpy" -m pip install --quiet --upgrade "${py_deps[@]}"
    fi

    local -a pkg_pip_args=(--quiet --no-deps)
    if "$vpy" -c 'import setuptools' >/dev/null 2>&1; then
        pkg_pip_args+=(--no-build-isolation)
    fi
    "$vpy" -m pip install "${pkg_pip_args[@]}" "$source_dir"

    # Comprobar que altr carga y que PySide6 viene del sistema, no del venv
    VIRTUAL_ENV="$new_venv" "$vpy" - "$new_venv" <<'PY'
import pathlib, sys
import PySide6, altr
venv = pathlib.Path(sys.argv[1]).resolve()
pyside_path = pathlib.Path(PySide6.__file__).resolve()
if pyside_path.is_relative_to(venv):
    raise SystemExit(f"Error: PySide6 vino de pip ({pyside_path}) en vez del sistema.")
PY

    printf 'repo=%s\nversion=%s\n' "$repo" "$version" > "$new_venv/.altr-installed"

    # --- Preparar --piper antes de tocar la instalación actual ---
    local piper_rel_id=""
    local voice_name="es_AR-daniela-high"
    local onnx_dest="$voices_dir/$voice_name.onnx"
    local json_dest="$voices_dir/$voice_name.onnx.json"
    if [[ "$with_piper" -eq 1 ]]; then
        if ! command -v curl >/dev/null 2>&1; then
            echo "Falta curl para bajar la voz de Piper." >&2
            return 1
        fi
        echo "Instalando Piper en un entorno propio..."
        mkdir -p "$piper_releases_dir" "$voices_dir"
        piper_rel_id="$(date +%Y%m%d-%H%M%S)-$$"
        new_piper_venv="$piper_releases_dir/$piper_rel_id"
        _ALTR_NEW_PIPER_VENV="$new_piper_venv"
        python3 -m venv "$new_piper_venv"
        "$new_piper_venv/bin/python" -m pip install --quiet --upgrade piper-tts

        local voice_base="https://huggingface.co/rhasspy/piper-voices/resolve/main/es/es_AR/daniela/high"
        local onnx_sha="7ceb1fc0dab349418c5b54a639ae9ee595212d7c9ea422220d8419163d5cc985"
        local json_sha="aedbf69647e1d754c62ecf8e0366ca5f16af3e768e3c6b5329af6eb6bde3852b"

        altr_sha256_ok() {
            local file="$1" expected="$2"
            [[ -f "$file" ]] || return 1
            local got=""
            got="$(python3 - "$file" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1048576), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"
            [[ "$got" == "$expected" ]]
        }

        altr_download_verified() {
            local url="$1" dest="$2" expected="$3"
            if altr_sha256_ok "$dest" "$expected"; then
                return 0
            fi
            local tmp_dl=""
            tmp_dl="$tmp_dir/$(basename "$dest")"
            echo "Descargando $(basename "$dest")..."
            curl -fsSL -H "User-Agent: AltR-Installer" "$url" -o "$tmp_dl"
            if ! altr_sha256_ok "$tmp_dl" "$expected"; then
                rm -f "$tmp_dl"
                echo "Error: la suma SHA-256 de $(basename "$dest") no coincide." >&2
                return 1
            fi
            mv -f "$tmp_dl" "$dest"
        }

        altr_download_verified "$voice_base/$voice_name.onnx" "$onnx_dest" "$onnx_sha"
        altr_download_verified "$voice_base/$voice_name.onnx.json" "$json_dest" "$json_sha"
    fi

    # --- Activar la versión nueva (si falla al cambiar, vuelve a la anterior) ---
    local old_target=""
    local old_dir_backup=""
    if [[ -L "$venv_link" ]]; then
        old_target="$(readlink "$venv_link")"
    elif [[ -d "$venv_link" ]]; then
        old_dir_backup="$install_dir/venv.old.$$"
    fi

    local was_running=0
    if altr_stop_running; then
        was_running=1
    fi

    altr_rollback_swap() {
        if [[ -n "$old_target" ]]; then
            ln -sfn "$old_target" "$venv_link"
        elif [[ -n "$old_dir_backup" && -d "$old_dir_backup" && ! -e "$venv_link" ]]; then
            mv "$old_dir_backup" "$venv_link"
        fi
        if [[ "$was_running" -eq 1 && "$no_start" -eq 0 && -x "$bin_link" ]]; then
            nohup "$bin_link" >/dev/null 2>&1 </dev/null &
        fi
    }

    if [[ -n "$old_dir_backup" ]]; then
        mv "$venv_link" "$old_dir_backup"
    fi
    local tmp_link="$install_dir/.venv-link.$$"
    if ! (ln -sfn "releases/$rel_id" "$tmp_link" && mv -Tf "$tmp_link" "$venv_link"); then
        rm -f "$tmp_link"
        altr_rollback_swap
        return 1
    fi
    _ALTR_COMMITTED=1

    # Comando ~/.local/bin/altr, ícono y entrada de menú
    mkdir -p "$bin_dir" "$app_dir" "$icon_dir"
    ln -sfn "$venv_link/bin/altr" "$bin_link"

    cat > "$icon_file" <<'EOF'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <rect x="2" y="2" width="60" height="60" rx="14" ry="14" fill="#1f2937"/>
  <polygon points="14,25 24,25 34,16 34,48 24,39 14,39" fill="#ffffff"/>
  <path d="M40.5,24.5 A11,11 0 0,1 40.5,39.5" fill="none" stroke="#ffffff" stroke-width="3.2" stroke-linecap="round"/>
  <path d="M46.5,19 A18,18 0 0,1 46.5,45" fill="none" stroke="#ffffff" stroke-width="3.2" stroke-linecap="round"/>
</svg>
EOF

    local quoted_bin=""
    quoted_bin="$(altr_desktop_quote "$bin_link")"

    cat > "$desktop_file" <<EOF
[Desktop Entry]
Type=Application
Name=AltR
Comment=Lee en voz alta el texto seleccionado
Exec=$quoted_bin
Icon=altr
Terminal=false
Categories=Utility;Accessibility;
StartupNotify=false
EOF

    if [[ "$autostart" -eq 1 ]]; then
        mkdir -p "$(dirname "$autostart_file")"
        cat > "$autostart_file" <<EOF
[Desktop Entry]
Type=Application
Name=AltR
Comment=Lee en voz alta el texto seleccionado
Exec=$quoted_bin
Icon=altr
Terminal=false
Categories=Utility;Accessibility;
X-GNOME-Autostart-enabled=true
EOF
        echo "AltR arrancará con la sesión."
    fi

    # Limpiar versiones anteriores una vez que la nueva ya está en su lugar
    if [[ -n "$old_target" ]]; then
        local old_abs=""
        if [[ "$old_target" = /* ]]; then
            old_abs="$old_target"
        else
            old_abs="$install_dir/$old_target"
        fi
        if [[ "$old_abs" != "$new_venv" && "$old_abs" == "$releases_dir/"* && -d "$old_abs" ]]; then
            rm -rf "$old_abs"
        fi
    fi
    if [[ -n "$old_dir_backup" && -d "$old_dir_backup" ]]; then
        rm -rf "$old_dir_backup"
    fi

    # --- Activar --piper y configurar config.toml ---
    if [[ "$with_piper" -eq 1 ]]; then
        local old_piper_target=""
        if [[ -L "$piper_venv_link" ]]; then
            old_piper_target="$(readlink "$piper_venv_link")"
        fi
        local tmp_plink="$install_dir/.piper-link.$$"
        ln -sfn "piper-releases/$piper_rel_id" "$tmp_plink"
        mv -Tf "$tmp_plink" "$piper_venv_link"
        _ALTR_PIPER_COMMITTED=1

        if [[ -n "$old_piper_target" ]]; then
            local old_pabs=""
            if [[ "$old_piper_target" = /* ]]; then
                old_pabs="$old_piper_target"
            else
                old_pabs="$install_dir/$old_piper_target"
            fi
            if [[ "$old_pabs" != "$new_piper_venv" && "$old_pabs" == "$piper_releases_dir/"* && -d "$old_pabs" ]]; then
                rm -rf "$old_pabs"
            fi
        fi

        local piper_bin="$piper_venv_link/bin/piper"
        "$venv_link/bin/python" - "$config_toml" "$piper_bin" "$onnx_dest" <<'PY'
import os, sys, tomllib
from pathlib import Path
import tomlkit
from altr.config import ensure_config, parse_config

cfg_path = Path(sys.argv[1])
piper_bin = sys.argv[2]
model_path = sys.argv[3]

existed = cfg_path.exists()
ensure_config(cfg_path)
text = cfg_path.read_text(encoding="utf-8")
doc = tomlkit.parse(text)

if existed:
    tts_sec = doc.get("tts", {})
    prev = str(tts_sec.get("provider", "edge"))
    if prev != "edge":
        cur_args = list(doc.get("command", {}).get("args", [])) if prev == "command" else []
        already_piper = bool(cur_args) and str(cur_args[0]) == piper_bin
        if not already_piper:
            print(f"Aviso: ya tenías elegido el motor '{prev}' en {cfg_path}; lo cambio a 'command' (Piper).")

if "tts" not in doc:
    doc.add(tomlkit.nl())
    doc.add("tts", tomlkit.table())
doc["tts"]["provider"] = "command"

if "command" not in doc:
    doc.add(tomlkit.nl())
    doc.add("command", tomlkit.table())
doc["command"]["args"] = [
    piper_bin, "--model", model_path,
    "--length_scale", "{length_scale}", "--output_file", "{output}",
]
doc["command"]["stdin"] = True
doc["command"]["output_ext"] = "wav"

out = tomlkit.dumps(doc)
parse_config(tomllib.loads(out), cfg_path)
tmp = cfg_path.with_name(cfg_path.name + ".tmp")
tmp.write_text(out, encoding="utf-8")
os.replace(tmp, cfg_path)
PY
        echo "Piper listo con la voz $voice_name (funciona sin internet)."
    fi

    # Volver a abrir si estaba corriendo, o abrir en Hyprland en instalación nueva
    if [[ "$no_start" -eq 0 ]]; then
        if [[ "$was_running" -eq 1 ]]; then
            nohup "$bin_link" >/dev/null 2>&1 </dev/null &
        elif [[ "$on_hyprland" -eq 1 && -S "$runtime_dir/hypr/${HYPRLAND_INSTANCE_SIGNATURE}/.socket2.sock" ]]; then
            nohup "$bin_link" >/dev/null 2>&1 </dev/null &
        fi
    fi

    case ":$PATH:" in
        *":$bin_dir:"*) ;;
        *) echo "Nota: agregá $bin_dir a tu PATH para correr 'altr' desde cualquier terminal." ;;
    esac

    echo "Listo. Seleccioná texto en cualquier programa y apretá Ctrl+Alt+R (Ctrl+Alt+S corta)."
    echo "Configuración: $config_toml (o corré: altr --settings)."
}

altr_install_main "$@"
