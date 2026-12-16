{ lib, stdenvNoCC, python3, makeWrapper, runCommand }:

let
  python = python3.withPackages (packages: [ packages.pillow ]);
  package = stdenvNoCC.mkDerivation {
    pname = "kiosk-image-preview";
    version = "1";
    dontUnpack = true;
    dontBuild = true;
    nativeBuildInputs = [ makeWrapper ];
    installPhase = ''
      runHook preInstall
      install -Dm644 ${../scripts/kiosk-image-preview.py} "$out/libexec/kiosk-image-preview.py"
      makeWrapper ${python3}/bin/python3 "$out/bin/kiosk-image-preview" \
        --set PYTHONPATH "${python}/${python3.sitePackages}" \
        --set PYTHONNOUSERSITE 1 \
        --set PYTHONDONTWRITEBYTECODE 1 \
        --add-flags "-s -P $out/libexec/kiosk-image-preview.py"
      runHook postInstall
    '';
    meta = {
      description = "Bounded raster preview decoder for the kiosk USB picker";
      platforms = lib.platforms.linux;
      license = lib.licenses.agpl3Only;
    };
  };

  tests = runCommand "kiosk-image-preview-tests" {
    nativeBuildInputs = [ python ];
  } ''
    export KIOSK_IMAGE_PREVIEW=${package}/bin/kiosk-image-preview
    # The supported raster codecs must be present in the shipped environment.
    ${python}/bin/python3 -c 'from PIL import features; assert all(features.check(name) for name in ("jpg", "webp", "libtiff"))'
    ${python}/bin/python3 ${../tests/test_image_preview.py}
    mkdir -p "$out"
    printf 'Pinned Pillow decoder and packaged executable checks passed.\n' > "$out/result.txt"
  '';
in
{ inherit package tests; }
