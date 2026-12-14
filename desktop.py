"""Install only the current user's optional desktop entry."""
from pathlib import Path
import os
from backend import ROOT

appdir = Path(os.getenv("XDG_DATA_HOME",Path.home()/".local/share"))/"applications"
appdir.mkdir(parents=True,exist_ok=True)
path = appdir/"loda-miner-2.desktop"


def quoted(path):
    text = str(path).replace("\\","\\\\").replace('"','\\"')
    text = text.replace("$","\\$").replace("`","\\`").replace("%","%%")
    return '"'+text+'"'


actions = {"Start":("启动 CPU 搜索","Start CPU search","start.sh"),
           "Stop":("安全停止","Stop","stop.sh"),
           "Status":("运行状态","Status","desktop-status.sh"),
           "Report":("成果图鉴","Atlas","report.sh")}
lines = ["[Desktop Entry]","Type=Application","Name=LODA Miner 2.0",
         "Comment=Local mathematical program atlas and search controls",
         "Comment[zh_CN]=本地数学程序图鉴与挖掘控制","Terminal=false",
         "Exec="+quoted(ROOT/"report.sh"),"Icon="+str(ROOT/"sigma.svg"),
         "Categories=Education;Math;","Actions=Start;Stop;Status;Report;"]
for key,(zh,en,script) in actions.items():
    lines.extend(["",f"[Desktop Action {key}]",f"Name={en}",f"Name[zh_CN]={zh}",
                  "Exec="+quoted(ROOT/script)])
path.write_text("\n".join(lines)+"\n")
print(path)
