#!/bin/zsh
set -eu
MODULE_PROJECT="$(cd -- "$(dirname -- "$0")" && pwd)"
SLICER_APP="${SLICER_APP:-$HOME/Applications/3D Slicer 5.13.0 2026-10-22.app}"
mkdir -p "$MODULE_PROJECT/local-data"
MARKUPS_MODULES="$MODULE_PROJECT/local-data/extensions/ExtraMarkups/lib/Slicer-5.13/qt-loadable-modules"
if [[ ! -f "$MARKUPS_MODULES/libqSlicerShapeModule.dylib" ]]; then
  print '缺少圆形工具依赖，请先运行 .venv/bin/python scripts/prepare_markups.py。'
  exit 1
fi
runtime_dir="$MODULE_PROJECT/local-data"
module_libraries="$MARKUPS_MODULES${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
slicer_args=(
  --disable-settings --ignore-slicerrc --no-splash
  --additional-module-paths "$MARKUPS_MODULES" "$MODULE_PROJECT/PneumoconiosisAnnotator"
  --python-script "$MODULE_PROJECT/scripts/start.py"
)
if [[ "$(sw_vers -productVersion)" == 27.* && "${SLICER_APP:t}" == "3D Slicer 5.13.0 2026-10-22.app" ]]; then
  # This Qt build crashes while creating native macOS menu icons, before start.py.
  menu_dir="$runtime_dir/macos-menu-workaround"
  menu_library="$menu_dir/qt-menu-universal.dylib"
  menu_source="$MODULE_PROJECT/scripts/macos_window_menus.c"
  mkdir -p "$menu_dir"
  if [[ ! -f "$menu_library" || "$menu_source" -nt "$menu_library" ]]; then
    build_dir="$(mktemp -d "$menu_dir/build.XXXXXX")"
    trap 'rmdir "$build_dir" 2>/dev/null || true' EXIT
    xcrun clang -arch arm64 -arch x86_64 -dynamiclib "$menu_source" -o "$build_dir/menu.dylib"
    mv "$build_dir/menu.dylib" "$menu_library"
    rmdir "$build_dir"
  fi
  # On this OS/build pair a LaunchServices launch can lose mouse events even
  # while Qt timers and accessibility actions continue to work.
  exec /usr/bin/python3 - "$MODULE_PROJECT" "$SLICER_APP/Contents/MacOS/Slicer" \
    "$module_libraries" "$menu_library" "${slicer_args[@]}" <<'PY'
import os
from pathlib import Path
import subprocess
import sys

project, executable, libraries, menus, *arguments = sys.argv[1:]
environment = dict(os.environ, DYLD_LIBRARY_PATH=libraries, DYLD_INSERT_LIBRARIES=menus)
with (Path(project) / "local-data" / "slicer.log").open("ab") as log:
    subprocess.Popen([executable, *arguments], cwd=project, env=environment,
                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True)
PY
fi
slicer_env=(--env "DYLD_LIBRARY_PATH=$module_libraries")
if [[ -n "${PNEUMO_DATA_ROOT:-}" ]]; then
  slicer_env+=(--env "PNEUMO_DATA_ROOT=$PNEUMO_DATA_ROOT")
fi
exec open -n -a "$SLICER_APP" "${slicer_env[@]}" \
  --stdout "$runtime_dir/slicer.log" --stderr "$runtime_dir/slicer.log" \
  --args "${slicer_args[@]}"
