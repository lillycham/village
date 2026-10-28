{
  description = "village: a small local-model social network simulation";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-darwin" "x86_64-darwin" "aarch64-linux" "x86_64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (s: f nixpkgs.legacyPackages.${s});

      # LFM3 needs llama.cpp b11960 (v0.8.0) or newer. nixpkgs had 0.7.0 on 2026-10-28.
      # Drop this override when nixpkgs catches up.
      llamaNew = pkgs: pkgs.llama-cpp.overrideAttrs (old: rec {
        version = "0.8.0";
        src = pkgs.fetchFromGitHub {
          owner = "ggml-org";
          repo = "llama.cpp";
          tag = "v${version}";
          hash = "sha256-WQAtD8Hos6fEtgPQId7nZiLGyP4asAMKJYEXZid1nqc=";
        };
        npmDepsHash = "sha256-XLtEZsSFdk+2SyfXzBp8HQ2e27PQPpDCn1YjePU1/9w=";
      });
    in
    {
      # village itself needs only the Python standard library.
      # llama-cpp gives you llama-server; huggingface-hub gives you `hf` to fetch a model.
      packages = forAll (pkgs: { llama-cpp-new = llamaNew pkgs; });

      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [ pkgs.python3 (llamaNew pkgs) pkgs.python3Packages.huggingface-hub ];
        };
      });
    };
}
