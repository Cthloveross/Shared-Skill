"""Local case files. Catalog entries are dated teaching records, separate from the original source sites."""
import csv
from pathlib import Path

from openpyxl import Workbook


def file(root, name, body):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.strip() + "\n")


def prepare_inputs(short_id, exec_dir, gt_dir):
    n = int(short_id.rsplit("-", 1)[-1])
    root = Path(exec_dir)
    docs = {
        1: {
            "registry.md": "Internal mirror inventory, 2025-07-15. origin URLs identify fictional project records.\nProject | URL | Primary language | Stars\nDelta Forge | https://github.example/delta/forge | Rust | 18452\nFast Archive | https://github.example/fast/archive | Rust | 21913\nQuartz Server | https://github.example/quartz/server | Go | 24561\nClipbird | https://github.example/clip/bird | Rust | 14990",
            "commits.csv": "project,oldest_commit,default_branch\ndelta/forge,2020-04-19,main\nfast/archive,2017-03-08,main\nquartz/server,2021-08-30,main\nclip/bird,2019-02-11,trunk",
            "trees.csv": "project,branch,paths\ndelta/forge,main,Cargo.toml;src/main.rs;deny.toml\nfast/archive,main,Cargo.toml;deny.toml\nquartz/server,main,go.mod;docs/deny.toml\nclip/bird,feature-audit,deny.toml\nclip/bird,trunk,src/main.rs;Cargo.toml"},
        2: {"article17.txt": 'GDPR, Article 17, Right to erasure. Paragraph 1(c): "the data subject objects to the processing pursuant to Article 21(1) and there are no overriding legitimate grounds for the processing, or the data subject objects to the processing pursuant to Article 21(2)".',
            "recitals.txt": 'Recital 65 concerns erasure, including where retention infringes the Regulation. Recital 47 reviews legitimate interest as a lawful basis for processing.\n\nRecital 69 addresses the right to object, including processing "on grounds of the legitimate interests of a controller or a third party". It places the burden on the controller to show compelling grounds overriding the interests or rights of the data subject.',
            "article21.txt": 'Article 21(1) provides for objection on grounds relating to the data subject’s particular situation to processing based on Article 6(1)(e) or (f). The controller must stop unless it demonstrates compelling legitimate grounds overriding the interests, rights and freedoms of the data subject, or grounds concerning legal claims.'},
        3: {"heritage-register.md": "Heritage register | Zhaozhou (Anji) Bridge, Xiao River, Zhao County, Hebei, China. The Sui-era stone arch was built between about 595 and 605 CE, under master builder Li Chun. Flat single main arch with paired open spandrels.\nAlso catalogued: Guangji Bridge, Chaozhou, first built in 1171; segmental pontoon in its central section.",
            "engineering-chronicle.md": "Engineering chronology, Sui bridges | Li Chun completed the open-spandrel stone Anji Bridge by about 605 CE. It crosses the Xiao River south of today's Zhao County, Hebei. The construction span is conventionally given as about 595–605; exact start year varies by account.\nLugou Bridge: Beijing, completed in the Jin dynasty, multiple main arches."},
        4: {"proceedings.md": "Teaching proceedings extract, NeurIPS 2024 exercise; fictional papers. Final accepted list: Latent Map Calibration (Massachusetts Institute of Technology); Bounded Replay Windows (MIT); Signs of Drift (MIT Media Lab); Signal Routing at Scale (MIT Lincoln Laboratory); Lattice Stream Kernels (EPFL). Snapshot after decisions, 2024-12-12. Submitted papers may be absent from proceedings."},
        5: {"trajectory.md": "Mission operations event summary | 12 November 2014. Traffic from Philae continued after initial contact at Agilkia. Two separate free-flight intervals followed surface contacts before a third contact brought the lander to rest at Abydos, on comet 67P/Churyumov–Gerasimenko. A contact and a subsequent free flight together constitute a bounce.",
            "instrument.md": "Instrument science timeline | Philae on 67P. Sensors recorded three separate touchdown events. After each of the first two, the lander was moving away from the surface again. It remained at the final site.\nThe orbiter Rosetta itself was a different vehicle and had a different end-of-mission event.",
            "preview.md": "Pre-landing preview: The harpoons are intended to anchor the lander at first contact. This is a plan written before touchdown, not an observation."},
        6: {"collection.md":"Teaching collection register NG1314 | Hans Holbein the Younger, The Ambassadors (1533). Collection owner: National Gallery, London. An acquisition record does not establish the display room on a particular date.",
            "gallery-rotation.md":"Fictional gallery exercise schedule. During June 2025 NG1314 was off display. Effective 2025-07-01 it returned to Room 4, National Gallery, London, with no announced end date. Room assignments are reviewed weekly.",
            "loan-list.md":"Fictional loans ledger, 2025-07-15. No loan open for NG1314. A loan ending 2025-09-01 applies to inventory NG1244, a different painting."},
        7: {"packages.md":"Fictional package index, snapshot 2025-07-15.\nstripe-wire | https://pypi.example/project/stripe-wire/ | Python | Stripe REST payments client\nstripe-mockup | https://pypi.example/project/stripe-mockup/ | Python | mock fixtures only\nbillway | https://pypi.example/project/billway/ | Python | Stripe REST client",
            "activity.csv":"name,latest_commit,license\nstripe-wire,2025-06-22,MIT\nstripe-mockup,2025-07-10,Apache-2.0\nbillway,2024-11-03,MIT",
            "ci.md":"README and coverage index (test jobs, main branch). stripe-wire: 87% statement coverage. stripe-mockup: 96% statement coverage. billway: 79% statement coverage."},
        8: {"auth-overview.md":"The public application uses OAuth 2.0 for delegated access. All callback settings are documented in the deployment configuration.\n\nSeparate notes on PKCE are maintained by the client library team.",
            "upgrade-notes.md":"PKCE is enabled in supported mobile clients. This document describes a configuration update only.",
            "handoff.txt":"OAuth 2.0 documentation was reviewed on Friday. No vulnerability advisory is attached."},
        9: {"rfc-index.md":"Standards index extract for RFC 9114: HTTP/3; June 2022; M. Bishop, editor (Mike Bishop). The specification maps HTTP semantics over QUIC. RFC 9000 specifies the underlying QUIC transport. Source record: https://www.rfc-editor.org/rfc/rfc9114.html",
            "draft-index.md":"IETF Datatracker record: https://datatracker.ietf.org/doc/draft-ietf-quic-http/ . Working group draft repository: https://github.com/quicwg/base-drafts . The supplied extract indexes versions and the published successor; it omits the IESG approval event date. Publication month alone does not establish approval date.",
            "protocol-bulletin.md":"Local editorial digest, July 2022: the HTTP/3 specification was published last month as RFC 9114. It describes HTTP over QUIC. RFC 9110 concerns HTTP semantics."},
        10: {"approval-history.md":"US regulatory timeline summary for this exercise: osimertinib (Tagrisso) originally received accelerated FDA approval for a defined EGFR T790M-positive metastatic NSCLC indication on November 13, 2015. Subsequent indication expansions have other dates. This exercise concerns the original approval.",
             "review-index.md":"Source index for the original 2015 decision: AURA extension and AURA2. The BENCH identifiers in the exercise CSV are fictional later trial records and are not citations in the original review."},
    }[n]
    directory = "legal_docs" if n == 2 else "project_docs" if n == 8 else "archive"
    for name, text in docs.items():
        file(root, directory + "/" + name, text)
    if n == 4:
        rows = [("Paper Title", "First Author Affiliation"), ("Latent Map Calibration","Massachusetts Institute of Technology"),
                ("Bounded Replay Windows","MIT"), ("Thin Graph Atlases","MIT"), ("Signs of Drift","MIT Media Lab"),
                ("Signal Routing at Scale","MIT Lincoln Laboratory"), ("Lattice Stream Kernels","EPFL")]
        book = Workbook()
        for row in rows:
            book.active.append(row)
        (root / "data").mkdir(exist_ok=True)
        book.save(root / "data/conference_papers_2024.xlsx")
    if n == 10:
        file(root, "data/clinical_trials.csv", """trial_id,drug_name,phase,primary_outcome,enrollment_count,institution,completion_date
BENCH-201,osimertinib,3,OS,641,Eastfield Institute,2021-03-18
BENCH-202,osimertinib,3,PFS,633,Riverside Centre,2022-05-16
BENCH-203,osimertinib,3,OS,500,Lakeside Institute,2020-09-06
BENCH-204,osimertinib,2,OS,618,Western Centre,2023-02-11
BENCH-205,gefitinib,3,OS,620,Western Centre,2020-08-08
BENCH-206,osimertinib,3,OS,705,Harbor Research Centre,2023-11-09""")
