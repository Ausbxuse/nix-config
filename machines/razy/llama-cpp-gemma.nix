# llama.cpp at the build LESLEY's Gemma was tried with (b12282, 10 November 2026: Gemma 4's chat
# template, Anthropic's /v1/messages, --reasoning off; nixpkgs has v0.6.0), for razy's RTX 5090 only.
{
  lib,
  llama-cpp,
  fetchFromGitHub,
  nodejs_latest,
  npmHooks,
}:
(llama-cpp.override {cudaSupport = true;}).overrideAttrs (o: {
  version = "b12282";
  src = fetchFromGitHub {
    owner = "ggml-org";
    repo = "llama.cpp";
    tag = "b12282";
    hash = "sha256-rQpM78V4BOJ4YAyfMWAjgYSXuCVVc/j6CfK3qbpddVc=";
  };
  patches = [];
  # Its tests aren't needed here (one, test-kv-cache, fails to link at this build).
  doCheck = false;
  # Without the server's own chat page (nobody opens it), so without npm.
  nativeBuildInputs = lib.filter (p: p != nodejs_latest && p != npmHooks.npmConfigHook) o.nativeBuildInputs;
  npmDeps = null;
  preConfigure = "";
  cmakeFlags =
    o.cmakeFlags
    ++ [
      "-DLLAMA_BUILD_TESTS=OFF"
      "-DLLAMA_BUILD_UI=OFF"
      "-DLLAMA_USE_PREBUILT_UI=OFF"
      "-DLLAMA_BUILD_NUMBER=12282"
      "-DCMAKE_CUDA_ARCHITECTURES=120"
    ];
})
