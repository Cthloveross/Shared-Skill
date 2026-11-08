import io
import tarfile
import unittest

from scripts.wildclawbench.frozen_web_references import EvidenceGap
from scripts.wildclawbench.frozen_web_references_conferences import main_tex


def archive_with(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


class MainTexTest(unittest.TestCase):
    def test_primary_source_bytes_preserved(self):
        main = b"\\documentclass{article}\n\\begin{document}\nActual paper\n\\end{document}\n"
        raw = archive_with({"paper.tex": main, "tables.tex": b"A table", "comment.tex": b"% \\documentclass{article}\n% \\begin{document}\n"})
        self.assertEqual(main_tex(raw), ("paper.tex", main))

    def test_ambiguous_top_level_sources_fail_closed(self):
        main = b"\\documentclass{article}\n\\begin{document}\n"
        with self.assertRaises(EvidenceGap):
            main_tex(archive_with({"one.tex": main, "two.tex": main}))


if __name__ == "__main__":
    unittest.main()
