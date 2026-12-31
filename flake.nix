{
  description = "Development shell for live-quiz (Python, Node.js, and Playwright Chromium runtime libs)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  };

  outputs =
    { nixpkgs, ... }:
    let
      systems = [ "x86_64-linux" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};

          # Shared libraries required by Playwright's downloaded Chromium binary and bundled Node driver on NixOS.
          runtimeLibs = with pkgs; [
            stdenv.cc.cc.lib
            nspr
            nss
            glib
            atk
            at-spi2-atk
            at-spi2-core
            dbus
            libxkbcommon
            libgbm
            alsa-lib
            cups
            expat
            libdrm
            pango
            cairo
            systemd
            libx11
            libxcomposite
            libxdamage
            libxext
            libxfixes
            libxrandr
            libxcb
          ];
        in
        {
          default = pkgs.mkShell {
            packages = with pkgs; [
              python311
              uv
              nodejs_22
            ];

            # Why: provide Chromium runtime libs via LD_LIBRARY_PATH instead of
            # pkgs.playwright-driver.browsers (and leave PLAYWRIGHT_BROWSERS_PATH unset)
            # to avoid browser/driver version drift against playwright pinned in uv.lock.
            shellHook = ''
              export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath runtimeLibs}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
            '';
          };
        }
      );
    };
}
