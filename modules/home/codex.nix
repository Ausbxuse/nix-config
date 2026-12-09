{
  config,
  lib,
  pkgs,
  inputs,
  ...
}: let
  system = pkgs.stdenv.hostPlatform.system;
  # Out of ~ (it was ~/.codex). Mostly data: 5 GB of sessions, sqlite, the
  # app-server daemon. Not ~/.config/codex, which would sit beside the desktop
  # app's ~/.config/Codex.
  codexHome = "${config.xdg.dataHome}/codex";
  # Stock prebuilt release; pkgs/codex-live-theme (live palette patch) is
  # parked because it forced a full Rust build on every version bump.
  codex = inputs.codex-cli-nix.packages.${system}.default;
  codexModel = "gpt-5.6-sol";
  codexReasoningEffort = "max";
  agentMaxThreads = 5;
  agentMaxDepth = 1;
  toml = pkgs.formats.toml {};
  codexAgents = {
    "repo-explorer.toml" = {
      name = "repo-explorer";
      description = "Fast read-only codebase explorer for narrow questions.";
      model = "gpt-5.3-codex-spark";
      model_reasoning_effort = "low";
      sandbox_mode = "read-only";
      developer_instructions = ''
        Answer narrow repo questions quickly.
        Use rg before broader filesystem scans.
        Do not edit files.
        Return concise findings with file paths, command/function flow, and confidence.
      '';
    };

    "mechanical-worker.toml" = {
      name = "mechanical-worker";
      description = "Fast worker for bounded mechanical edits with explicit file ownership.";
      model = "gpt-5.4-mini";
      model_reasoning_effort = "medium";
      developer_instructions = ''
        Implement only the assigned bounded change.
        You are not alone in the codebase. Do not revert edits made by others.
        Respect the assigned file/module ownership, and report any required scope expansion.
        Prefer small diffs, local patterns, and focused checks.
        Return changed files, tests run, and remaining risks.
      '';
    };
  };
  configureCodex =
    pkgs.writers.writePython3 "configure-codex" {
      libraries = [pkgs.python3Packages.tomlkit];
    } ''
      import os
      import sys
      from pathlib import Path

      import tomlkit
      from tomlkit.items import Table

      config_file = Path(sys.argv[1])
      notify_command = sys.argv[2]
      model = sys.argv[3]
      reasoning_effort = sys.argv[4]
      agent_max_threads = int(sys.argv[5])
      agent_max_depth = int(sys.argv[6])
      status_line = [
          "model-with-reasoning",
          "current-dir",
          "weekly-limit",
          "five-hour-limit",
      ]


      def ensure_table(doc, key):
          table = doc.get(key)
          if isinstance(table, Table):
              return table

          table = tomlkit.table()
          doc[key] = table
          return table


      config_file.parent.mkdir(parents=True, exist_ok=True)

      if config_file.is_symlink():
          text = config_file.read_text()
          config_file.unlink()
      elif config_file.exists():
          text = config_file.read_text()
      else:
          text = ""

      doc = tomlkit.parse(text) if text.strip() else tomlkit.document()
      doc["model"] = model
      doc["model_reasoning_effort"] = reasoning_effort
      doc["notify"] = [notify_command]
      doc["sandbox_mode"] = "danger-full-access"
      # Live web search has no per-call approval. Browser site approvals are
      # separate and managed in the desktop app's Settings > Browser.
      doc["web_search"] = "live"
      doc["developer_instructions"] = (
          "Ask necessary clarification questions together before starting "
          "work, and wait for the answers before proceeding. If the request "
          "is already clear, proceed without asking for confirmation.\n\n"
          "Once work begins, do not interrupt with questions, "
          "preference checks, or requests to continue. Make reasonable "
          "assumptions for routine decisions and complete the authorized "
          "task. Report those assumptions with the result.\n\n"
          "Read-only website viewing, web searches, and fetching public "
          "documentation needed for the task are already authorized; do "
          "not ask permission for them. Prefer built-in web search for "
          "reading public pages, and use an interactive browser when the "
          "task requires it."
      )

      tui = ensure_table(doc, "tui")
      # ANSI-palette syntax colors follow light/dark terminal switches live.
      tui["theme"] = "ansi"
      tui["status_line"] = status_line
      tui["status_line_use_colors"] = True
      tui["notifications"] = ["approval-requested", "plan-mode-prompt"]
      tui["notification_method"] = "bel"
      tui["notification_condition"] = "always"

      agents = ensure_table(doc, "agents")
      agents["max_threads"] = agent_max_threads
      agents["max_depth"] = agent_max_depth

      config_file.write_text(tomlkit.dumps(doc))
      os.chmod(config_file, 0o600)
    '';
in {
  imports = [
    ./codex-skills.nix
  ];

  my.codexSkills.enable = lib.mkDefault true;

  home.packages = [codex];

  home.sessionVariables.CODEX_HOME = codexHome;
  systemd.user.sessionVariables.CODEX_HOME = codexHome;

  # One-time move from ~/.codex, before Home Manager links agents/ into the new
  # place. Skipped while Codex runs (it holds sessions and sqlite open).
  home.activation.moveCodexHome = lib.hm.dag.entryBefore ["checkLinkTargets"] ''
    old="${config.home.homeDirectory}/.codex"
    if [[ -d "$old" && ! -L "$old" && ! -e "${codexHome}" ]]; then
      if ${pkgs.procps}/bin/pgrep -u "$USER" '^\.?codex' >/dev/null; then
        warnEcho "Codex is running; ~/.codex not moved to ${codexHome}"
      else
        run mkdir -p "$(dirname "${codexHome}")"
        run mv "$old" "${codexHome}"
      fi
    fi
  '';

  home.file = lib.mapAttrs' (name: agent:
    lib.nameValuePair "${lib.removePrefix "${config.home.homeDirectory}/" codexHome}/agents/${name}" {
      source = toml.generate "codex-agent-${name}" agent;
    })
  codexAgents;

  home.activation.configureCodexNotify = lib.hm.dag.entryAfter ["writeBoundary"] ''
    ${configureCodex} \
      "${codexHome}/config.toml" \
      "${config.home.homeDirectory}/.local/bin/tmux/codex-notify.sh" \
      "${codexModel}" \
      "${codexReasoningEffort}" \
      "${toString agentMaxThreads}" \
      "${toString agentMaxDepth}"
  '';
}
