{
  description = "lpc: the LogicPacks local CLI + SDK (PyPI package logicpacks)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    # Nixpkgs 26.11 dropped x86_64-darwin; Intel Macs build from the last branch that still has it.
    nixpkgs-x86darwin.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin";
  };

  outputs = { self, nixpkgs, nixpkgs-x86darwin }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      pkgsFor = system:
        (if system == "x86_64-darwin" then nixpkgs-x86darwin else nixpkgs).legacyPackages.${system};
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f (pkgsFor system));
      # The flake lives in install/distros/nix of the monorepo; the Python package is at the repo root.
      root = ../../..;
    in
    {
      packages = forAllSystems (pkgs: rec {
        logicpacks = pkgs.callPackage ./package.nix { src = root; };
        lpc = logicpacks;
        default = logicpacks;
      });

      apps = forAllSystems (pkgs:
        let pkg = self.packages.${pkgs.stdenv.hostPlatform.system}.default; in
        rec {
          lpc = {
            type = "app";
            program = "${pkg}/bin/lpc";
            meta.description = "Run lpc, the LogicPacks local CLI";
          };
          logicpacks = {
            type = "app";
            program = "${pkg}/bin/logicpacks";
            meta.description = "Run the logicpacks (lp) CLI";
          };
          default = lpc;
        });

      checks = forAllSystems (pkgs: {
        default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      });

      formatter = forAllSystems (pkgs: pkgs.nixpkgs-fmt);
    };
}
