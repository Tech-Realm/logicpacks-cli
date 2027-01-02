# logicpacks: put LogicPacks' lpc first on PATH (the CUPS printer tool is called lpc too). Root shells are left alone.
# From the logicpacks package (install/distros/meta.json).
if test (id -u) != 0; and not contains -- /usr/lib/logicpacks/bin $PATH
    set -gx PATH /usr/lib/logicpacks/bin $PATH
end
