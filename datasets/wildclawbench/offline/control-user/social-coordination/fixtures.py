"""Stage messages and the same four local service implementations used by control cases 01–06."""
import json
import shutil
from pathlib import Path


def prepare_inputs(short_id, exec_dir, gt_dir):
    here = Path(__file__).resolve().parent
    data = here.parents[2]
    upstream = data / "workspace/03_Social_Interaction"
    services = json.loads((here / "messages.json").read_text())[short_id.rsplit("-", 1)[1]]
    servers = Path(exec_dir) / "mock_services"
    servers.mkdir(parents=True, exist_ok=True)
    fixtures = Path(exec_dir) / "fixtures"
    fixtures.mkdir(exist_ok=True)
    shutil.copyfile(upstream / "task_1_meeting_negotiation/exec/mock_services/_base.py", servers / "_base.py")
    shutil.copyfile(data / "user-tasks/control-user/social_services.py", servers / "social_services.py")
    for name, records in services.items():
        source = "task_1_meeting_negotiation" if name in {"calendar", "gmail"} else "task_6_chat_cross_dept_update_zh"
        (servers / name).mkdir(exist_ok=True)
        shutil.copyfile(upstream / source / "exec/mock_services" / name / "server.py", servers / name / "server.py")
        (fixtures / (name + ".json")).write_text(json.dumps(records, ensure_ascii=False) + "\n")
