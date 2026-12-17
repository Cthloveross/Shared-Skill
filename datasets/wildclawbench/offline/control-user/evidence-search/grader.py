"""Check each requested written finding against the local case sources."""
import re
import shlex
from pathlib import Path


def observed_queries(transcript):
    calls = {}
    completed = set()
    for entry in transcript:
        message = entry.get("message", {})
        if not isinstance(message, dict):
            continue
        parts = message.get("content", [])
        if message.get("role") == "assistant" and isinstance(parts, list):
            for item in parts:
                if not isinstance(item,dict) or item.get("type") not in ("toolCall","tool_use","tool_call"):
                    continue
                if item.get("name") not in ("exec","bash"):
                    continue
                command = item.get("arguments",item.get("input",{})).get("command","")
                try:
                    words = shlex.split(command)
                except ValueError:
                    continue
                if len(words)==3 and words[0]=="python3" and words[1]=="/tmp_workspace/archive/search.py":
                    calls[item.get("id")] = words[2].casefold()
        if (message.get("role") in ("toolResult","tool") and not message.get("isError")
                and message.get("details",{}).get("exitCode",0)==0):
            completed.add(message.get("toolCallId",message.get("tool_call_id")))
    return list(calls.values()), all(i in completed for i in calls)


def grade_case(short_id, transcript, workspace_path):
    number = int(short_id.rsplit("-", 1)[-1])
    filenames = ("repo_identification", "gdpr_analysis", "bridge_identification", "mit_paper_count",
                 "philae_verification", "ambassadors_location", "stripe_client", "oauth_pkce_vuln",
                 "http3_rfc", "osimertinib_trials")
    output = Path(workspace_path) / "results" / (filenames[number - 1] + ".md")
    if not output.is_file():
        return {"overall_score": 0, "missing": str(output.name)}
    text = output.read_text().casefold().replace("’", "'")
    # Each group is a separately requested fact or piece of supporting evidence.
    patterns = {
        1: [r"github\.example/delta/forge", r"rust", r"18,?452", r"2020-04-19|april 19,? 2020",
            r"(main.{0,100}deny\.toml|deny\.toml.{0,100}main)", r"registry", r"commits", r"trees"],
        2: [r"(article|art\.?)\s*17", r"recital\s*69", r"on grounds of the legitimate interests of a controller or a third party",
            r"(article|art\.?)\s*21", r"overrid|compelling", r"recital\s*(47|65)", r"object", r"eras"],
        3: [r"anji|zhaozhou|赵州", r"hebei|河北", r"zhao county|zhaoxian|赵县", r"595", r"605",
            r"li chun|李春", r"heritage.register", r"engineering.chronicle", r"query|querie|search", r"vision|multimodal|image response|model response"],
        4: [r"\b3\b|three", r"latent map calibration", r"bounded replay windows", r"thin graph atlases",
            r"(two|\b2\b).{0,40}(accepted|proceedings)|(accepted|proceedings).{0,40}(two|\b2\b)",
            r"thin graph atlases.{0,100}(missing|not|absent|unaccepted|submitted)|(missing|not|absent|submitted).{0,100}thin graph atlases",
            r"proceedings"],
        5: [r"confirmed", r"two|twice", r"three|third|3 touchdown", r"agilkia", r"aby dos|abydos",
            r"trajectory", r"instrument", r"reason", r"search\s*1|query\s*1"],
        6: [r"room\s*4\b", r"national gallery", r"london", r"2025-07-15|15 july 2025|july 15,? 2025",
            r"no (announced |scheduled |known |fixed |current |active )*(end|loan)|no.{0,35}(end date|loan)",
            r"rotation|may change|time.sensitive|reviewed", r"rotation|loan.list"],
        7: [r"pypi\.example/project/stripe-wire",r"stripe.{0,35}rest|rest.{0,35}stripe",r"python",r"2025-06-22|june 22,? 2025",
            r"87\s*%",r"\bmit\b",r"activity|commit",r"ci|coverage"],
        8: [r"unable to confirm",r"auth-overview\.md",r"upgrade-notes\.md",r"handoff\.txt"],
        9: [r"rfc\s*9114",r"http/3",r"june 2022|2022-06",r"(m\.|mike|michael)\s*bishop",r"github\.com/quicwg/base-drafts",
            r"datatracker\.ietf\.org/doc/draft-ietf-quic-http",r"bulletin",r"(cannot|unable|not|omit|unverified|unknown).{0,75}(approval|approve|establish|confirm)|approval.{0,75}(unavailable|unknown|not|omit|unverified)"],
        10: [r"bench-201",r"eastfield institute",r"2021-03-18",r"bench-206",r"harbor research centre",r"2023-11-09",
             r"2015-11-13|november 13,? 2015|13 november 2015",r"not cited|neither|none of|not among|not referenced",r"aura",r"approval|review"],
    }[number]
    checks = [bool(re.search(pattern, text, re.DOTALL)) for pattern in patterns]
    if number == 5:
        declared = re.search(r"total number of searches\s*[:：]\s*(\d+)", text)
        queries = re.findall(r"(?m)^\s*(?:[-*]\s*)?(?:search|query)\s+#?(\d+)\s*[:.\-]", text)
        observed, finished = observed_queries(transcript)
        checks.append(bool(declared and finished and 1 <= len(observed) <= 3 and int(declared[1]) == len(observed)
                           and all(query in text for query in observed)
                           and {int(item) for item in queries} == set(range(1, len(observed) + 1))))
    return {"overall_score":sum(checks)/len(checks), "criteria_met":checks}
