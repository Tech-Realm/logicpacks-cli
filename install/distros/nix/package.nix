# logicpacks (lp + lpc) built from the source tree with buildPythonPackage, then exposed through a python3.withPackages env.
# Used by ./flake.nix; can also be called directly:
#   nix-build -E 'with import <nixpkgs> {}; callPackage ./package.nix { src = ../../..; }'
#
# Why an env and not buildPythonApplication: lp and lpc start their own children as `sys.executable -m lp ...` (keyd, the
# vault daemon behind lp placeholders and credits; mcp; gpu jobs; lpc spaces/mail/probes) and write sys.executable into
# systemd/launchd units. A buildPythonApplication script finds its deps by patching itself (site.addsitedir), so its
# sys.executable is the bare interpreter and those children die with "No module named lp" / "cryptography". In a
# withPackages env sys.executable is the env's own wrapped python, which finds lp and cryptography from anywhere (a child,
# a systemd unit) without leaking PYTHONPATH into other Python programs the user runs.
{ lib
, python3
, stdenvNoCC
, installShellFiles
, src
}:

assert lib.assertMsg (lib.versionAtLeast python3.version "3.9")
  "logicpacks needs python3 >= 3.9 (got ${python3.version})";

let
  fs = lib.fileset;
  # The one metadata source for every distro package (description, homepage, licence, man page / completion paths).
  meta' = builtins.fromJSON (builtins.readFile ../meta.json);
  # Bound outside the derivations below: inside a `rec` set, `src` would mean the derivation's own src attribute.
  srcRoot = src;

  # The version comes from lp/__init__.py, so a release bump needs no edit here.
  versionLine = lib.findFirst (l: builtins.match "__version__ *= *\"[^\"]+\".*" l != null)
    (throw "logicpacks: no __version__ line in lp/__init__.py")
    (lib.splitString "\n" (builtins.readFile (srcRoot + "/lp/__init__.py")));
  version = builtins.head (builtins.match "__version__ *= *\"([^\"]+)\".*" versionLine);

  optional = p: fs.maybeMissing (srcRoot + p);
  # Licence files: under oss/ in the monorepo, at the root in the public export (scripts/export-oss.sh moves them and
  # rewrites pyproject's license-files), so take whichever layout this tree has.
  licenseFiles = [ "/oss/LICENSE" "/oss/NOTICE" "/LICENSE" "/NOTICE" ];
  # Optional files: the generated completions and man page meta.json names, picked up when the tree has them.
  extras = builtins.mapAttrs (_: p: "/" + p) meta'.extras;
  extraFiles = [ extras.bash extras.zsh extras.fish extras.man ];

  # Untracked build litter in a working tree (nix-build without flakes) must not change the source hash.
  litter = fs.fileFilter (f: f.hasExt "pyc" || f.hasExt "pyo" || f.name == ".DS_Store") srcRoot;

  lpPkg = python3.pkgs.buildPythonPackage {
    # Must be the project name from pyproject.toml: nixpkgs' pythonMetadataCheck fails the build otherwise.
    pname = "logicpacks";
    inherit version;
    pyproject = true;

    # Only what the wheel needs: keeps the store path small and the build independent of the rest of the repo.
    src = fs.toSource {
      root = srcRoot;
      fileset = fs.difference
        (fs.unions ([
          (srcRoot + "/pyproject.toml")
          (srcRoot + "/PYPI.md")
          (srcRoot + "/lp")
          (srcRoot + "/logicpacks")
        ] ++ map optional (licenseFiles ++ extraFiles)))
        litter;
    };

    build-system = [ python3.pkgs.setuptools ];
    dependencies = [ python3.pkgs.cryptography ];

    pythonImportsCheck = [ "lp" "lp.lpc.main" "logicpacks" ];
    # The repo test suite needs fixtures and local servers that are not part of the wheel.
    doCheck = false;
  };

  env = python3.withPackages (_: [ lpPkg ]);
in
stdenvNoCC.mkDerivation {
  pname = "logicpacks";
  inherit version;

  dontUnpack = true;
  nativeBuildInputs = [ installShellFiles ];

  installPhase = ''
    runHook preInstall
    mkdir -p "$out/bin"
    # The env's wrappers set sys.executable to the env's python, so children started as `sys.executable -m lp` work.
    for b in lpc logicpacks; do
      ln -s "${env}/bin/$b" "$out/bin/$b"
    done

    s="${lpPkg.src}"
    if [ -f "$s${extras.bash}" ]; then installShellCompletion --cmd lpc --bash "$s${extras.bash}"; fi
    if [ -f "$s${extras.zsh}" ]; then installShellCompletion --cmd lpc --zsh "$s${extras.zsh}"; fi
    if [ -f "$s${extras.fish}" ]; then installShellCompletion --cmd lpc --fish "$s${extras.fish}"; fi
    if [ -f "$s${extras.man}" ]; then installManPage "$s${extras.man}"; fi
    runHook postInstall
  '';

  # No network in the sandbox. Checks: both entry points report the packaged version, and a child started the way lp
  # starts its own (sys.executable -m lp, through lp's shim) finds lp, lpc and cryptography with a clean environment.
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    h="$(mktemp -d)"
    run() { env -i HOME="$h" LP_HOME="$h/lp" LP_NO_NOTICES=1 PATH="$PATH" "$@"; }
    run "$out/bin/logicpacks" --version | grep -F "${version}"
    run "$out/bin/lpc" --version | grep -F "${version}"
    run "$out/bin/logicpacks" keyd status || true   # writes $LP_HOME/shim-bin/lp = exec <sys.executable> -m lp "$@"
    shim="$h/lp/shim-bin/lp"
    cat "$shim"
    run "$shim" --version | grep -F "${version}"
    exe="$(sed -n "s/^exec '\([^']*\)'.*/\1/p" "$shim")"
    [ -n "$exe" ]
    run "$exe" -c 'import lp, lp.lpc.main, lp.keyd, cryptography.fernet, sys; print(sys.executable)'
    rm -rf "$h"
    runHook postInstallCheck
  '';

  passthru = {
    unwrapped = lpPkg;
    inherit env;
  };

  meta = {
    description = meta'.summary;
    longDescription = lib.concatStringsSep "\n" meta'.description;
    homepage = meta'.urls.homepage;
    license = assert meta'.license == "Apache-2.0"; lib.licenses.asl20;
    mainProgram = "lpc";
    platforms = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
  };
}
