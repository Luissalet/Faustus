"""Evidence about the inputs in a linked test must stay local to each change."""
import subprocess

import pytest

from src import unchanged_siblings as us


WRITES = """def export(settings):
    output['width'] = settings['WIDTH']
    output['height'] = settings['HEIGHT']
"""
READS = """def render(settings):
    x = settings['style'].get('width', settings['WIDTH'])
    y = settings['style'].get(
        'rows',
        settings['style'].get('height', settings['HEIGHT']))
"""
CALLS = """from pkg.reader import render

def test_grid():
    render({'style': {
        'width': 12345,
        'height': 67890,
    }})
    render({'style': {'rows': 10}})
"""
NEW = """def export(settings):
    output['rows'] = settings['HEIGHT']
    output['columns'] = settings['WIDTH']
"""


def _run(root, writes=WRITES, reads=READS, calls=CALLS, new=NEW):
    seen = {}
    for path, source in [('pkg/export.py', writes), ('pkg/reader.py', reads), ('tests/test_grid.py', calls)]:
        file = root / path
        file.parent.mkdir(exist_ok=True)
        file.write_text(source, encoding='utf-8')
        results = '\n'.join(f'{path}:{i}:{line}' for i, line in enumerate(source.splitlines(), 1))
        us.observe(seen, 'grep', '', results, False)
    for args in (['init', '-q'], ['add', '-A'], ['commit', '-qm', 'base']):
        subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                        *args], check=True, capture_output=True)
    (root / 'pkg/export.py').write_text(new, encoding='utf-8')
    own = ['pkg/export.py']
    pairs = us.unchanged_siblings(str(root), own, own, seen)
    links = us.test_links(str(root), pairs, own)
    return pairs, links


def test_reordered_writes_are_paired_by_their_unchanged_context(tmp_path):
    pairs, _ = _run(tmp_path, reads=READS.replace("x = ", "x = 'rows', "))
    assert pairs == [('pkg/reader.py', 2, 'pkg/export.py', 3, 'earlier'),
                     ('pkg/reader.py', 5, 'pkg/export.py', 2, 'new')]


def test_both_notes_show_only_locations_of_literal_inputs_for_each_pair(tmp_path):
    pairs, links = _run(tmp_path)
    assert links == {'pkg/reader.py': ('tests/test_grid.py', 1)}
    for render in (us.edit_note, us.audit_addendum):
        first = render([pairs[0]], links)
        second = render([pairs[1]], links)
        assert 'earlier key at line 5' in first and 'replacement key unseen in those inputs' in first
        assert 'earlier key at line 6' in second and 'replacement key at line 8' in second
        assert 'line 8' not in first and 'unseen' not in second
        for word in ('width', 'height', 'columns', 'rows', '12345', '67890', 'style', 'render'):
            assert word not in first + second


def test_replacement_only_is_also_evidence(tmp_path):
    pairs, links = _run(tmp_path, calls=CALLS.replace("'width'", "'columns'"))
    note = us.edit_note([pairs[0]], links)
    assert 'earlier key unseen in those inputs' in note and 'replacement key at line 5' in note


@pytest.mark.parametrize('calls', [
    CALLS.replace('style', 'other'),
    CALLS.replace('    render(', '    compare('),
    CALLS.replace('    render(', '    thunk = lambda: render('),
    CALLS.replace("{'style':", "{**defaults, 'style':"),
    CALLS.replace("{'style':", "{'style': {}, 'style':"),
    CALLS.replace("'style': {", "'style': {**defaults, "),
    CALLS.replace('def test_grid()', 'def helper()'),
    CALLS.replace('def test_grid()', 'if TYPE_CHECKING:\n def test_grid()'),
    "from pkg.reader import render\ndef test_grid():\n    assert render({}) == {'style': {'width': 9}}\n",
])
def test_unrelated_or_ambiguous_inputs_leave_only_the_import(tmp_path, calls):
    pairs, links = _run(tmp_path, calls=calls)
    assert pairs and links
    assert us.edit_note(pairs, links) == us.edit_note(pairs, dict(links))


def test_ambiguous_writes_do_not_assign_keys_by_position(tmp_path):
    pairs, links = _run(tmp_path, writes=WRITES.replace('HEIGHT', 'WIDTH'), new=NEW.replace('HEIGHT', 'WIDTH'))
    assert not pairs or all(pair[-1] == 'unknown' for pair in pairs)
    assert us.audit_addendum(pairs, links) == us.audit_addendum(pairs, dict(links))


def test_separate_calls_are_distinguished_from_keys_supplied_together(tmp_path):
    calls = CALLS.replace("render({'style': {'rows'", "render({'style': {'width': 9, 'columns': 10, 'rows'")
    pairs, links = _run(tmp_path, calls=calls)
    assert 'seen together' in us.edit_note([pairs[0]], links)
    assert 'seen only separately' in us.edit_note([pairs[1]], links)
    assert us.test_links(str(tmp_path), pairs, ['tests/test_grid.py']) == {}


def test_class_method_and_deeper_path_with_a_different_input_shape(tmp_path):
    reads = ('class View:\n    @classmethod\n    def render(cls, settings):\n'
             "        return settings['theme']['style'].get('width', settings['WIDTH'])\n")
    calls = ("from pkg.reader import View\nclass TestView:\n    def test_theme(self):\n"
             "        self.render({'style': {'columns': 23}})\n"
             "        self.render({'theme': {'style': {'width': 19}}})\n")
    pairs, links = _run(tmp_path, calls=calls, reads=reads)
    assert 'earlier key at line 5, replacement key unseen in those inputs' in us.audit_addendum(pairs, links)


def test_second_parameter_is_not_matched_against_first_argument(tmp_path):
    pairs, links = _run(tmp_path, reads=READS.replace('render(settings)', 'render(data, settings)'))
    assert pairs and links and us.edit_note(pairs, links) == us.edit_note(pairs, dict(links))


def test_unrelated_insertions_do_not_supply_a_replacement(tmp_path):
    pairs, _ = _run(tmp_path, new=NEW.replace("    output['columns']", "    trace('widths')\n    output['columns']"))
    assert pairs == [('pkg/reader.py', 2, 'pkg/export.py', 4, 'earlier'),
                     ('pkg/reader.py', 5, 'pkg/export.py', 2, 'new')]


def test_wrapping_the_replacement_maintains_the_original_link(tmp_path):
    new = WRITES.replace("['width'] = settings['WIDTH']", "['columns'] = (\n        settings['WIDTH'])")
    pairs, _ = _run(tmp_path, new=new)
    assert pairs == [('pkg/reader.py', 2, 'pkg/export.py', 2, 'earlier')]
