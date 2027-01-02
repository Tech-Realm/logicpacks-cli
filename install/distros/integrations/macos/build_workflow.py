"""Writes the "Open with LogicPacks" Quick Action bundle (Contents/Info.plist + Contents/document.wflow) from
open-with-lpc.sh, so the shell body has one source. Run after editing open-with-lpc.sh:

    python3 install/distros/integrations/macos/build_workflow.py          # rewrite the bundle
    python3 install/distros/integrations/macos/build_workflow.py --check  # exit 1 when the bundle is stale

Stdlib only (plistlib). The bundle is an Automator "Quick Action" (servicesMenu workflow) for Finder that takes
folders and runs one "Run Shell Script" action (/bin/bash, input as arguments).
"""
import os
import plistlib
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLE = os.path.join(HERE, "Open with LogicPacks.workflow")
MENU_TITLE = "Open with LogicPacks"
FOLDER_INPUT = "com.apple.Automator.fileSystemObject.folder"


def script_text():
    with open(os.path.join(HERE, "open-with-lpc.sh"), encoding="utf-8") as f:
        return f.read()


def info_plist():
    return {
        "CFBundleDevelopmentRegion": "en_US",
        "CFBundleIdentifier": "io.logicpacks.open-with",
        "CFBundleName": MENU_TITLE,
        "CFBundleShortVersionString": "1.0",
        "NSServices": [{
            "NSBackgroundColorName": "background",
            "NSIconName": "NSActionTemplate",
            "NSMenuItem": {"default": MENU_TITLE},
            "NSMessage": "runWorkflowAsService",
            "NSRequiredContext": {"NSApplicationIdentifier": "com.apple.finder"},
            "NSSendFileTypes": ["public.folder"],
        }],
    }


def document_wflow():
    run_shell = {
        "AMAccepts": {"Container": "List", "Optional": True, "Types": ["com.apple.cocoa.path"]},
        "AMActionVersion": "2.0.3",
        "AMApplication": ["Automator"],
        "AMParameterProperties": {
            "COMMAND_STRING": {}, "CheckedForUserDefaultShell": {}, "inputMethod": {}, "shell": {}, "source": {},
        },
        "AMProvides": {"Container": "List", "Types": ["com.apple.cocoa.string"]},
        "ActionBundlePath": "/System/Library/Automator/Run Shell Script.action",
        "ActionName": "Run Shell Script",
        "ActionParameters": {
            "COMMAND_STRING": script_text(),
            "CheckedForUserDefaultShell": True,
            "inputMethod": 1,            # 1 = pass input as arguments ("$@"), 0 = to stdin
            "shell": "/bin/bash",
            "source": "",
        },
        "BundleIdentifier": "com.apple.RunShellScript",
        "CFBundleVersion": "2.0.3",
        "CanShowSelectedItemsWhenRun": False,
        "CanShowWhenRun": True,
        "Category": ["AMCategoryUtilities"],
        "Class Name": "RunShellScriptAction",
        "InputUUID": "6C1B4E0A-1F7B-4C47-9C8E-2B1D7A0E5F01",
        "Keywords": ["Shell", "Script", "Command", "Run", "Unix"],
        "OutputUUID": "6C1B4E0A-1F7B-4C47-9C8E-2B1D7A0E5F02",
        "UUID": "6C1B4E0A-1F7B-4C47-9C8E-2B1D7A0E5F03",
        "UnlocalizedApplications": ["Automator"],
        "arguments": {
            "0": {"default value": 0, "name": "inputMethod", "required": "0", "type": "0", "uuid": "0"},
            "1": {"default value": False, "name": "CheckedForUserDefaultShell", "required": "0", "type": "0", "uuid": "1"},
            "2": {"default value": "", "name": "source", "required": "0", "type": "0", "uuid": "2"},
            "3": {"default value": "", "name": "COMMAND_STRING", "required": "0", "type": "0", "uuid": "3"},
            "4": {"default value": "/bin/sh", "name": "shell", "required": "0", "type": "0", "uuid": "4"},
        },
        "isViewVisible": 1,
        "location": "309.000000:253.000000",
        "nibPath": "/System/Library/Automator/Run Shell Script.action/Contents/Resources/Base.lproj/main.nib",
    }
    return {
        "AMApplicationBuild": "523",
        "AMApplicationVersion": "2.10",
        "AMDocumentVersion": "2",
        "actions": [{"action": run_shell, "isViewVisible": 1}],
        "connectors": {},
        "workflowMetaData": {
            "applicationBundleIDsByPath": {},
            "applicationPaths": [],
            "inputTypeIdentifier": FOLDER_INPUT,
            "outputTypeIdentifier": "com.apple.Automator.nothing",
            "presentationMode": 15,
            "processesInput": 0,
            "serviceApplicationBundleID": "com.apple.finder",
            "serviceApplicationPath": "/System/Library/CoreServices/Finder.app",
            "serviceInputTypeIdentifier": FOLDER_INPUT,
            "serviceOutputTypeIdentifier": "com.apple.Automator.nothing",
            "serviceProcessesInput": 0,
            "systemImageName": "NSActionTemplate",
            "useAutomaticInputType": 0,
            "workflowTypeIdentifier": "com.apple.Automator.servicesMenu",
        },
    }


def rendered():
    return {
        os.path.join(BUNDLE, "Contents", "Info.plist"): plistlib.dumps(info_plist(), sort_keys=True),
        os.path.join(BUNDLE, "Contents", "document.wflow"): plistlib.dumps(document_wflow(), sort_keys=True),
    }


def main(argv):
    stale = []
    for path, data in rendered().items():
        try:
            with open(path, "rb") as f:
                same = f.read() == data
        except OSError:
            same = False
        if not same:
            stale.append(path)
            if "--check" not in argv:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)
    if "--check" in argv:
        for p in stale:
            sys.stderr.write("stale: %s (run build_workflow.py)\n" % os.path.relpath(p, HERE))
        return 1 if stale else 0
    for p in stale:
        print("wrote %s" % os.path.relpath(p, HERE))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
