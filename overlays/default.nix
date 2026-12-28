{ inputs, ... }:

{
  additions =
    final: _prev:
    let
      linuxcnc-pkgs = import inputs.nixpkgs-linuxcnc {
        inherit (final.stdenv.hostPlatform) system;
        config.allowUnfree = true;
      };
    in
    {
      linuxcnc = linuxcnc-pkgs.linuxcnc.overrideAttrs (old: {
        patches = old.patches ++ [ ./xhc-whb04b-6.patch ];
        postPatch = old.postPatch + ''
          cp ${../linuxcnc/components/lathekins.comp} src/hal/components/lathekins.comp
        '';
      });

      inherit (linuxcnc-pkgs)
        mesaflash
        blt
        ;

      pythonPackagesExtensions = (_prev.pythonPackagesExtensions or [ ]) ++ [
        (_pythonFinal: _pythonPrev: {
          inherit (linuxcnc-pkgs.python3Packages) yapps;
        })
      ];
    };
}
