{ lib, stdenv, gtk3, gtk4, pkg-config, runCommand }:

let
  # Review both this patch and Chromium's GTK loader if the pin is upgraded.
  # This is scoped to the pinned Cage 0.2.0 session, which does not advertise
  # xdg-foreign exporters. Chromium therefore cannot retain a raw chooser
  # pointer in an asynchronous parent-handle export after idle cancellation.
  # A different compositor needs a new review of that upstream lifetime path.
  gtk = assert lib.assertMsg (gtk3.version == "3.24.43")
    "The kiosk native chooser guard must be reviewed for this GTK3 version";
    gtk3.overrideAttrs (old: {
      pname = "gtk+3-kiosk-file-chooser-guard";
      patches = (old.patches or []) ++ [ ../patches/gtk3-kiosk-file-chooser-guard.patch ];
    });

  loader = stdenv.mkDerivation {
    pname = "kiosk-gtk-guard-loader";
    version = "1";
    dontUnpack = true;
    nativeBuildInputs = [ pkg-config ];
    buildInputs = [ gtk ];
    buildPhase = ''
      runHook preBuild
      $CC -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared \
        '-DKIOSK_GTK_LIBRARY="${lib.getLib gtk}/lib/libgtk-3.so.0"' \
        $(pkg-config --cflags gtk+-3.0) \
        ${./kiosk-gtk-guard.c} -o libkiosk-gtk-guard.so \
        $(pkg-config --libs gtk+-3.0) -ldl \
        -Wl,-z,now -Wl,-z,defs -Wl,-soname,libkiosk-gtk-guard.so
      $CC -std=c11 -O2 -Wall -Wextra -Werror \
        ${./kiosk-gtk-guard-check.c} -o kiosk-gtk-guard-check \
        -L. -lkiosk-gtk-guard -Wl,-rpath,"$out/lib"
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      install -Dm755 libkiosk-gtk-guard.so "$out/lib/libkiosk-gtk-guard.so"
      install -Dm755 kiosk-gtk-guard-check "$out/bin/kiosk-gtk-guard-check"
      runHook postInstall
    '';
    meta = {
      description = "Fail-closed GTK3 loader for the kiosk browser";
      platforms = lib.platforms.linux;
      license = lib.licenses.agpl3Only;
    };
  };

  tests = runCommand "kiosk-gtk-guard-loader-tests" {
    nativeBuildInputs = [ stdenv.cc pkg-config ];
    buildInputs = [ gtk ];
  } ''
    # These are loader checks only; they neither initialize GTK nor use a
    # graphical display. An unguarded GTK must fail before main is reached.
    cat > probe.c <<'EOF'
    #include <stdio.h>
    int main(void) { puts("main reached"); return 0; }
    EOF
    $CC probe.c -o probe
    $CC -std=c11 -Wall -Wextra -Werror \
      $(pkg-config --cflags gtk+-3.0) ${../tests/test_gtk_guard_types.c} \
      -o type-check $(pkg-config --libs gtk+-3.0)
    export LD_PRELOAD=${loader}/lib/libkiosk-gtk-guard.so
    export LD_LIBRARY_PATH=${lib.makeLibraryPath [ gtk ]}
    ./probe > good.stdout
    grep -qx 'main reached' good.stdout
    ${loader}/bin/kiosk-gtk-guard-check
    ./type-check

    if LD_LIBRARY_PATH=${lib.makeLibraryPath [ gtk3 ]} ./probe > bad.stdout 2> bad.stderr; then
      echo "Unguarded GTK3 was allowed" >&2
      exit 1
    fi
    test ! -s bad.stdout
    grep -q 'refusing unguarded native file picker' bad.stderr

    if LD_PRELOAD=${lib.getLib gtk4}/lib/libgtk-4.so.1:${loader}/lib/libkiosk-gtk-guard.so \
      ./probe > gtk4.stdout 2> gtk4.stderr; then
      echo "GTK4 was allowed" >&2
      exit 1
    fi
    test ! -s gtk4.stdout
    grep -q 'GTK4 was already loaded' gtk4.stderr

    unset LD_PRELOAD LD_LIBRARY_PATH
    mkdir -p "$out"
    cp *.stdout *.stderr "$out/"
  '';
in
{ inherit gtk loader tests; }
