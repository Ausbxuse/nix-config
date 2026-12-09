# XDG stands for "Cross-Desktop Group", with X used to mean "cross".
# It's a bunch of specifications from freedesktop.org intended to standardize desktops and
# other GUI applications on various systems (primarily Unix-like) to be interoperable:
#   https://www.freedesktop.org/wiki/Specifications/
{config, ...}: {
  xdg = {
    configFile."mimeapps.list".force = true;
    # manage $XDG_CONFIG_HOME/mimeapps.list
    # xdg search all desktop entries from $XDG_DATA_DIRS, check it by command:
    #  echo $XDG_DATA_DIRS
    # the system-level desktop entries can be list by command:
    #   ls -l /run/current-system/sw/share/applications/
    # the user-level desktop entries can be list by command:
    #  ls /etc/profiles/per-user/$USER/share/applications/
    mimeApps = {
      enable = true;
      defaultApplications = let
        browser = ["firefox.desktop"];
        editor = ["nvim.desktop"];
        pdfviewer = ["sioyek.desktop" "org.pwmt.zathura.desktop"];
        mediaplayer = ["mpv.desktop"];
        # nixpkgs' LibreOffice installs writer/calc/impress.desktop; a missing
        # ID makes xdg-open fall through to any other handler, such as Calibre.
        writer = ["writer.desktop"];
        calc = ["calc.desktop"];
        impress = ["impress.desktop"];
      in {
        "application/json" = browser;
        "application/pdf" = pdfviewer;
        "application/x-shellscript" = editor;

        "text/html" = browser;
        "text/markdown" = editor;
        "text/xml" = browser;
        "text/plain" = editor;
        "text/x-nix" = editor;
        "text/x-python" = editor;
        "text/x-typst" = editor;
        "application/xml" = browser;
        "application/xhtml+xml" = browser;
        "application/xhtml_xml" = browser;
        "application/rdf+xml" = browser;
        "application/rss+xml" = browser;
        "application/x-extension-htm" = browser;
        "application/x-extension-html" = browser;
        "application/x-extension-shtml" = browser;
        "application/x-extension-xht" = browser;
        "application/x-extension-xhtml" = browser;
        "application/x-wine-extension-ini" = editor;

        # define default applications for some url schemes.
        "x-scheme-handler/about" = browser; # open `about:` url with `browser`
        "x-scheme-handler/ftp" = browser; # open `ftp:` url with `browser`
        "x-scheme-handler/http" = browser;
        "x-scheme-handler/https" = browser;
        # https://github.com/microsoft/vscode/issues/146408
        "x-scheme-handler/vscode" = ["code-url-handler.desktop"]; # open `vscode://` url with `code-url-handler.desktop`
        "x-scheme-handler/vscode-insiders" = ["code-insiders-url-handler.desktop"]; # open `vscode-insiders://` url with `code-insiders-url-handler.desktop`
        # all other unknown schemes will be opened by this default application.
        # "x-scheme-handler/unknown" = editor;

        "x-scheme-handler/tg" = ["org.telegram.desktop.desktop "];

        "audio/*" = mediaplayer;
        "video/mp4" = mediaplayer;
        "video/x-matroska" = mediaplayer;
        "video/webm" = mediaplayer;
        "video/quicktime" = mediaplayer;
        "video/x-msvideo" = mediaplayer;
        "video/x-ms-wmv" = mediaplayer;
        "video/mpeg" = mediaplayer;
        "video/ogg" = mediaplayer;
        "video/3gpp" = mediaplayer;
        "video/3gpp2" = mediaplayer;
        "video/x-flv" = mediaplayer;
        "video/mp2t" = mediaplayer;
        "application/msword" = writer; # .doc
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document" = writer; # .docx
        "application/vnd.ms-excel" = calc; # .xls
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" = calc; # .xlsx
        "application/vnd.ms-powerpoint" = impress; # .ppt
        "application/vnd.openxmlformats-officedocument.presentationml.presentation" = impress; # .pptx
        "application/vnd.oasis.opendocument.text" = writer; # .odt
        "application/vnd.oasis.opendocument.spreadsheet" = calc; # .ods
        "application/vnd.oasis.opendocument.presentation" = impress; # .odp
      };

      associations.added = let
        mediaplayer = ["mpv.desktop"];
      in {
        "video/mp4" = mediaplayer;
        "video/x-matroska" = mediaplayer;
        "video/webm" = mediaplayer;
        "video/quicktime" = mediaplayer;
        "video/x-msvideo" = mediaplayer;
        "video/x-ms-wmv" = mediaplayer;
        "video/mpeg" = mediaplayer;
        "video/ogg" = mediaplayer;
        "video/3gpp" = mediaplayer;
        "video/3gpp2" = mediaplayer;
        "video/x-flv" = mediaplayer;
        "video/mp2t" = mediaplayer;
      };

      associations.removed = {
        "video/mp4" = ["org.gnome.Showtime.desktop"];
        "video/x-matroska" = ["org.gnome.Showtime.desktop"];
      };
    };

    configFile."user-dirs.dirs".force = true;
    # Short, lowercase folders (doc, dl, media/…). Desktop,
    # Templates and Public point at $HOME, which is how the XDG spec turns
    # a folder off, so nothing recreates ~/Desktop, ~/Templates or ~/Public.
    userDirs = let
      home = config.home.homeDirectory;
    in {
      enable = true;
      createDirectories = true;
      setSessionVariables = true;
      desktop = home;
      documents = "${home}/doc";
      download = "${home}/dl";
      music = "${home}/media/music";
      pictures = "${home}/media/pictures";
      videos = "${home}/media/videos";
      projects = "${home}/src";
      templates = home;
      publicShare = home;
      extraConfig = {
        # GNOME Shell hardcodes <Pictures>/Screenshots (and <Videos>/Screencasts)
        # with no setting, so the folder keeps GNOME's name: the one exception
        # to the lowercase rule, owned by the app like Calibre's library layout.
        SCREENSHOTS = "${config.xdg.userDirs.pictures}/Screenshots";
      };
    };
  };

  # xdg.portal = {
  #   enable = true;
  #   extraPortals = [
  #     pkgs.xdg-desktop-portal-gtk
  #     # pkgs.xdg-desktop-portal-hyprland
  #   ];
  # };
}
