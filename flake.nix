{
  description = "NixOS config for cncnix - a CNC lathe machine running NixOS";

  inputs = {
    # Nixpkgs
    nixpkgs.url = "github:nixos/nixpkgs/nixos-26.11";
    nixpkgs-linuxcnc.url = "github:wucke13/nixpkgs/dev/wucke13/add-linuxcnc";

    # disko
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    { self, nixpkgs, ... }@inputs:
    let
      inherit (self) outputs;
      system = "x86_64-linux";
      pkgs = import nixpkgs {
        inherit system;
        overlays = [ self.overlays.additions ];
      };
    in
    {
      overlays = import ./overlays { inherit inputs; };
      # nixosModules = import ./modules/nixos;

      packages.${system} = {
        # LinuxCNC without realtime, for running linuxcnc/configs/my-lathe-sim on a PC.
        # Renders in software: drawing AXIS with radeonsi can hang AMD GPUs.
        linuxcnc-sim =
          let
            linuxcnc = pkgs.linuxcnc.overrideAttrs (old: {
              postPatch = old.postPatch + ''
                cp ${./linuxcnc/components/lathekins.comp} src/hal/components/lathekins.comp
              '';
            });
          in
          pkgs.writeShellScriptBin "linuxcnc-sim" ''
            export LIBGL_ALWAYS_SOFTWARE=1
            exec ${linuxcnc}/bin/linuxcnc "$@"
          '';
      };

      nixosConfigurations = {
        cncnix = nixpkgs.lib.nixosSystem {
          specialArgs = { inherit inputs outputs; };
          modules = [
            inputs.disko.nixosModules.disko
            ./nixos/configuration.nix
          ];
        };
      };
    };
}
