{
  description = "webide: phone-friendly file explorer, git diff viewer and editor for ~/projects";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  outputs = { self, nixpkgs }:
    let pkgs = nixpkgs.legacyPackages.x86_64-linux;
    in { devShells.x86_64-linux.default = pkgs.mkShell { packages = [ pkgs.python3 pkgs.git ]; }; };
}
