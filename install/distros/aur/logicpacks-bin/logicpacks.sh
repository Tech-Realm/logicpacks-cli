# logicpacks: put LogicPacks' lpc first on PATH. Another program is called lpc too (the CUPS printer tool,
# /usr/bin/lpc or /usr/sbin/lpc), and it may come first. From the logicpacks package (install/distros/meta.json).
# Root shells are left alone: lpc never needs root, and `sudo lpc` keeps running the printer tool.
if [ "$(id -u 2>/dev/null)" != 0 ]; then
    case ":${PATH}:" in
        *":/usr/lib/logicpacks/bin:"*) ;;
        *) PATH="/usr/lib/logicpacks/bin${PATH:+:$PATH}"; export PATH ;;
    esac
fi
