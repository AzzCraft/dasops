"""Ordinary product checks require executed cases from native JUnit reports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from dasops import scaffold_v15 as scaffold


PLAN = 'openspec/changes/orders/verification_plan.md'
CASE = 'tests.test_domain::test_invoice_total'


def _git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _plan(root, checks=None):
    checks = checks if checks is not None else [dict(id='orders', area='business', command='scripts/verify-orders', requiredTests=[CASE])]
    value = dict(schemaVersion=1, checks=checks)
    (root / PLAN).write_text('# Orders verification\n\n```das-product-checks\n' + json.dumps(value) + '\n```\n')
    return PLAN


def _script(root, body, name='verify-orders'):
    path = root / 'scripts' / name
    path.write_text(f'#!{sys.executable}\n' + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def product(tmp_path_factory):
    # These retained products are not registered for successful tmp_path cleanup:
    # their failed-check reports remain available for inspection after the tests.
    root = tmp_path_factory.mktemp('product-check-report')
    for name in ('scripts', 'tests', 'openspec/changes/orders'):
        (root / name).mkdir(parents=True)
    (root / '.gitignore').write_text('.cadence/out/\n__pycache__/\n.pytest_cache/\n')
    (root / 'orders.py').write_text('def invoice_total(unit_price_cents, quantity, discount_cents):\n    return unit_price_cents * quantity - discount_cents\n')
    (root / 'tests/test_domain.py').write_text(
        'import pytest\nfrom orders import invoice_total\n\n'
        'def test_invoice_total():\n    assert invoice_total(3000, 2, 500) == 5500\n\n'
        '@pytest.mark.skip(reason="optional gateway not selected by this plan")\n'
        'def test_optional_gateway():\n    raise AssertionError("must remain skipped")\n')
    script = root / 'scripts/verify-orders'
    script.write_text('#!/usr/bin/env bash\nset -euo pipefail\nexec ' + shlex.quote(sys.executable)
                      + ' -B -m pytest -q -p no:cacheprovider --junitxml="$DAS_TEST_REPORT" tests/test_domain.py\n')
    script.chmod(0o755)
    _plan(root)
    _git(root, 'init', '-q')
    _git(root, 'add', '.')
    _git(root, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'real invoice test')
    return root


def _check(root, *, has_ui=False):
    result = scaffold.run_product_checks(root, PLAN, has_ui=has_ui)
    receipt = result['checks'][0]
    assert json.loads((root / receipt['receiptPath']).read_text()) == receipt
    assert (root / receipt['stdoutPath']).is_file()
    assert (root / receipt['stderrPath']).is_file()
    assert result['qualification'] is False and receipt['qualification'] is False
    return result, receipt


def test_product_check_runs_real_domain_assertion_and_keeps_native_report(product):
    result, receipt = _check(product)
    assert result['ok'], result
    assert receipt['status'] == 'passed' and receipt['exitCode'] == 0
    assert receipt['executedCaseIds'] == [CASE]
    assert receipt['testcases'][1]['status'] == 'skipped'
    assert receipt['reportDigest'] == scaffold.digest((product / receipt['reportPath']).read_bytes())
    assert receipt['planDigest'] == scaffold.digest((product / PLAN).read_bytes())
    assert receipt['sourceRevision'] == _git(product, 'rev-parse', 'HEAD')
    assert receipt['sourceDirty'] is False and receipt['sourceAfter']['sourceDirty'] is False
    assert _git(product, 'status', '--porcelain') == ''
    # Nested suites still describe the same real executed cases.
    original = ET.fromstring((product / receipt['reportPath']).read_bytes())
    nested = ET.Element('testsuites'); outer = ET.SubElement(nested, 'testsuite', name='outer')
    outer.append(original)
    path = product / receipt['outputDirectory'] / 'nested.xml'
    path.write_bytes(ET.tostring(nested))
    parsed = scaffold.read_product_test_report(path, [CASE])
    assert not parsed['problems'] and parsed['executedCaseIds'] == [CASE]


def test_product_check_real_failed_assertion_retains_cases_and_diagnostics(product):
    (product / 'orders.py').write_text('def invoice_total(unit_price_cents, quantity, discount_cents):\n    return unit_price_cents * quantity\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed'
    assert receipt['exitCode'] == 1 and 'exit 1' in receipt['problem']
    assert receipt['sourceDirty'] is True
    assert receipt['testcases'][0] == dict(id=CASE, status='failed')
    assert CASE in receipt['executedCaseIds']
    assert 'assert 6000 == 5500' in (product / receipt['stdoutPath']).read_text()
    assert receipt['reportDigest'] == scaffold.digest((product / receipt['reportPath']).read_bytes())


def test_product_check_new_attempt_cannot_reuse_a_previous_report(product):
    _, first = _check(product)
    saved = (product / first['reportPath']).read_bytes()
    _script(product, 'pass\n')
    result, second = _check(product)
    assert not result['ok'] and 'regular input file required: junit.xml' in second['problem']
    assert first['outputDirectory'] != second['outputDirectory']
    assert (product / first['reportPath']).read_bytes() == saved
    assert not (product / second['reportPath']).exists()


@pytest.mark.parametrize('kind', ['empty', 'duplicate-id', 'duplicate-command', 'duplicate-required', 'empty-required',
                                 'wrong-schema-version', 'duplicate-block', 'duplicate-json-key', 'outside-command', 'non-executable'])
def test_product_check_plan_refuses_invalid_selection_before_execution(product, kind):
    block = dict(schemaVersion=1, checks=[dict(id='orders', area='business', command='scripts/verify-orders', requiredTests=[CASE])])
    if kind == 'empty': block['checks'] = []
    elif kind == 'duplicate-id':
        second = dict(block['checks'][0], command='scripts/another', requiredTests=['x::y'])
        _script(product, 'pass\n', 'another'); block['checks'].append(second)
    elif kind == 'duplicate-command': block['checks'].append(dict(block['checks'][0], id='other', requiredTests=['x::y']))
    elif kind == 'duplicate-required': block['checks'][0]['requiredTests'].append(CASE)
    elif kind == 'empty-required': block['checks'][0]['requiredTests'] = []
    elif kind == 'wrong-schema-version': block['schemaVersion'] = True
    elif kind == 'outside-command': block['checks'][0]['command'] = '../outside'
    elif kind == 'non-executable': (product / 'scripts/verify-orders').chmod(0o644)
    raw = '```das-product-checks\n' + json.dumps(block) + '\n```\n'
    if kind == 'duplicate-block': raw += raw
    if kind == 'duplicate-json-key': raw = raw.replace('"schemaVersion": 1', '"schemaVersion": 1, "schemaVersion": 1')
    (product / PLAN).write_text(raw)
    with pytest.raises(ValueError): scaffold.run_product_checks(product, PLAN)
    assert not (product / '.cadence/out/product-checks').exists()


@pytest.mark.parametrize('wrapper', [
    '<!--\n{}-->\n', '~~~~markdown\n{}~~~~\n', '````\n{}````\n',
    '<pre><code>\n{}</code></pre>\n', '<CODE class="example">\n{}</CODE>\n',
    '<pre\n class="example">\n{}</pre>\n', '<code class="example"\n>\n{}</code>\n',
    '<pre>\n<!-- </pre> -->\n{}</pre>\n',
    '<code>\n<code>Example</code>\n{}</code>\n',
    '<pre>\n{}</pre\n>\n',
])
def test_only_visible_product_plan_can_run(product, wrapper):
    plan = product / PLAN
    active = plan.read_text()
    archived = wrapper.format(active)
    plan.write_text(archived)
    with pytest.raises(ValueError, match='exactly one complete'):
        scaffold.run_product_checks(product, PLAN)
    assert not (product / '.cadence/out/product-checks').exists()
    plan.write_text(archived + active)
    assert _check(product)[0]['ok']


def test_product_plan_with_unterminated_second_block_is_rejected(product):
    with (product / PLAN).open('a') as stream:
        stream.write('```das-product-checks\n{}')
    with pytest.raises(ValueError, match='exactly one complete'):
        scaffold.run_product_checks(product, PLAN)


@pytest.mark.parametrize('prefix', ['Write a literal \\` here.', 'An unmatched ` in this paragraph.'])
def test_inline_marker_cannot_hide_the_next_plan_block(product, prefix):
    plan = product / PLAN
    plan.write_text(prefix + '\n\n' + plan.read_text() + '\nSee `README.md`.\n')
    assert _check(product)[0]['ok']


def test_product_check_plan_requires_explicit_change_plan_and_ui_command(product):
    with pytest.raises(ValueError, match='verification-plan'): scaffold.run_product_checks(product, None)
    with pytest.raises(ValueError, match='UI and mixed'): scaffold.run_product_checks(product, PLAN, has_ui=True)
    _plan(product, [dict(id='ui', area='frontend', command='scripts/verify-orders', requiredTests=[CASE])])
    with pytest.raises(ValueError, match='frontend checks must'): scaffold.run_product_checks(product, PLAN, has_ui=True)
    with pytest.raises(ValueError, match='verification-plan'): scaffold.run_frontend(product)
    (product / 'scripts/verify-orders').rename(product / 'scripts/verify-frontend')
    _plan(product, [dict(id='frontend', area='frontend', command='scripts/verify-frontend', requiredTests=[CASE])])
    passed = scaffold.run_frontend(product, PLAN)
    assert passed['status'] == 'passed' and passed['executedCaseIds'] == [CASE]
    _script(product, 'pass\n', 'verify-frontend')
    with pytest.raises(ValueError, match='junit.xml'): scaffold.run_frontend(product, PLAN)


def _xml(body='', **attributes):
    attrs = ''.join(' ' + key + '=' + json.dumps(value) for key, value in attributes.items())
    return '<testsuite><testcase classname="tests.test_domain" name="test_invoice_total"' + attrs + '>' + body + '</testcase></testsuite>'


@pytest.mark.parametrize('attribute', ['status', 'result'])
@pytest.mark.parametrize('body', ['', '<skipped/>'])
def test_optional_skip_is_counted_once_and_never_executes(tmp_path, attribute, body):
    report = tmp_path / 'junit.xml'
    optional = f'<testcase classname="db" name="gateway" {attribute}="skipped">{body}</testcase>'
    xml = _xml().replace('<testsuite>', '<testsuite tests="2" skipped="1">').replace('</testsuite>', optional + '</testsuite>')
    report.write_text(xml)
    result = scaffold.read_product_test_report(report, [CASE])
    assert not result['problems'] and result['executedCaseIds'] == [CASE]
    assert result['testcases'][1]['status'] == 'skipped'
    assert 'required testcase skipped: db::gateway' in scaffold.read_product_test_report(report, [CASE, 'db::gateway'])['problems']
    report.write_text(xml.replace('skipped="1"', 'skipped="0"'))
    assert 'JUnit skipped count differs from testcase nodes' in scaffold.read_product_test_report(report, [CASE])['problems']


@pytest.mark.parametrize('payload,problem', [
    ('<testsuite tests="4" failures="0"/>', 'zero testcase'),
    ('<testsuite><testcase classname="different" name="case"/></testsuite>', 'required testcase missing'),
    (_xml() .replace('</testsuite>', '<testcase classname="tests.test_domain" name="test_invoice_total"/></testsuite>'), 'duplicate testcase'),
    (_xml('<failure message="bad"/>'), 'failures or errors'),
    (_xml('<error message="bad"/>'), 'failures or errors'),
    (_xml('<skipped/>'), 'required testcase skipped'),
    (_xml(status='notrun'), 'explicitly not executed'),
    (_xml(result='suppressed'), 'explicitly not executed'),
    (_xml(status='failed'), 'declares failure'),
    ('<testsuites><system-out><testcase classname="tests.test_domain" name="test_invoice_total"/></system-out></testsuites>', 'outside a testsuite'),
    ('<testsuites><properties><testsuite><testcase classname="tests.test_domain" name="test_invoice_total"/></testsuite></properties></testsuites>', 'nested inside metadata'),
    ('<!DOCTYPE testsuite [<!ENTITY fake "value">]>' + _xml(), 'DTD'),
    (_xml('<attachment href="file:///etc/passwd"/>'), 'external references'),
    (_xml().replace('<testsuite>', '<testsuite tests="50">'), 'count differs'),
    ('<testsuite>', 'no element found'),
])
def test_product_check_refuses_bad_reports_even_with_exit_zero(product, payload, problem):
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text(' + repr(payload) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed' and receipt['exitCode'] == 0
    assert problem in receipt['problem']
    assert (product / receipt['reportPath']).read_text() == payload


def test_product_check_refuses_oversized_and_linked_inputs(product):
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_bytes(b"x" * ' + str(scaffold.PRODUCT_REPORT_LIMIT + 1) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and 'size limit' in receipt['problem']
    external = product.parent / (product.name + '-external.xml'); external.write_text(_xml())
    _script(product, 'import os\nos.symlink(' + repr(str(external)) + ', os.environ["DAS_TEST_REPORT"])\n')
    result, receipt = _check(product)
    assert not result['ok'] and 'local reference escapes its root' in receipt['problem']
    assert external.read_text() == _xml()
    (product / PLAN).write_bytes(b'x' * (scaffold.PRODUCT_PLAN_LIMIT + 1))
    with pytest.raises(ValueError, match='size limit'): scaffold.run_product_checks(product, PLAN)


@pytest.mark.parametrize('mutation,problem', [('head', 'source HEAD changed'), ('plan', 'plan changed'), ('command', 'command changed')])
def test_product_check_refuses_changed_execution_inputs(product, mutation, problem):
    body = 'import os,subprocess\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text(' + repr(_xml()) + ')\n'
    if mutation == 'head': body += 'subprocess.run(["git","-c","user.name=fixture","-c","user.email=fixture@example.invalid","commit","--allow-empty","-qm","changed during test"],check=True)\n'
    elif mutation == 'plan': body += 'with Path(' + repr(PLAN) + ').open("a") as stream: stream.write("\\nchanged\\n")\n'
    else: body += 'with Path(__file__).open("a") as stream: stream.write("\\n# changed\\n")\n'
    _script(product, body)
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed' and problem in receipt['problem']


@pytest.mark.parametrize('initial', ['clean', 'modified', 'untracked'])
def test_product_check_rejects_source_edit_after_a_real_pass(product, initial):
    script = product / 'scripts/verify-orders'
    script.write_text(script.read_text().replace('exec ', '') +
                      'echo "def invoice_total(*args): return 0" > orders.py\n')
    _git(product, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
         'commit', '-qam', 'exercise source drift')
    if initial == 'modified':
        with (product / 'orders.py').open('a') as stream:
            stream.write('# uncommitted input\n')
    elif initial == 'untracked':
        _git(product, 'rm', '--cached', 'orders.py')
    result, receipt = _check(product)
    assert receipt['exitCode'] == 0 and receipt['executedCaseIds'] == [CASE]
    assert not result['ok'] and 'source inputs changed' in receipt['problem']
    assert receipt['sourceDirty'] == (initial != 'clean')
    assert receipt['sourceAfter']['sourceDirty']
    assert receipt['reportDigest'] == scaffold.digest((product / receipt['reportPath']).read_bytes())


@pytest.mark.parametrize('between', ['unchanged', 'edit', 'commit'])
def test_product_checks_require_the_same_source_between_commands(product, monkeypatch, between):
    _plan(product, [dict(id='orders', area='business', command='scripts/verify-orders', requiredTests=[CASE]),
                    dict(id='later', area='database', command='scripts/later', requiredTests=['db::test_commit'])])
    xml = '<testsuite><testcase classname="db" name="test_commit"/></testsuite>'
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text(' + repr(xml) + ')\n', 'later')
    source = product / 'orders.py'
    source.write_text(source.read_text() + '# first edit\n')
    write_json = scaffold.write_json

    def after_receipt(path, record):
        write_json(path, record)
        if record['id'] == 'orders':
            if between == 'edit':
                source.write_text(source.read_text().replace(' - discount_cents', ''))
            elif between == 'commit':
                _git(product, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
                     'commit', '--allow-empty', '-qm', 'move HEAD')

    monkeypatch.setattr(scaffold, 'write_json', after_receipt)
    result, first = _check(product)
    assert first['status'] == 'passed' and first['sourceDirty']
    second = result['checks'][1]
    assert json.loads((product / second['receiptPath']).read_text()) == second
    if between == 'unchanged':
        assert result['ok'] and second['status'] == 'passed'
    else:
        assert not result['ok'] and second['status'] == 'failed'
        assert second['exitCode'] is None and 'source inputs changed between' in second['problem']


def test_product_check_preserves_nonzero_logs_and_stops_later_checks(product):
    _script(product, 'import sys\nprint("stdout failure")\nprint("stderr failure",file=sys.stderr)\nsys.exit(7)\n')
    _script(product, 'from pathlib import Path\nPath("must-not-run").write_text("bad")\n', 'later')
    _plan(product, [dict(id='orders', area='business', command='scripts/verify-orders', requiredTests=[CASE]),
                    dict(id='later', area='database', command='scripts/later', requiredTests=['db::test_commit'])])
    result, receipt = _check(product)
    assert not result['ok'] and receipt['exitCode'] == 7
    assert 'stdout failure' in receipt['problem'] and 'stderr failure' in receipt['problem']
    assert (product / receipt['stdoutPath']).read_text().strip() == 'stdout failure'
    assert (product / receipt['stderrPath']).read_text().strip() == 'stderr failure'
    assert result['checks'][1]['status'] == 'not_run' and not (product / 'must-not-run').exists()


def _scenario(product):
    (product / 'docs').mkdir()
    (product / 'docs/master_doc.md').write_text(
        '###### Workflow W1 — Invoice\n- **FR-001**: total\n'
        '  - **BDD scenarios**: `SCN-001` → `orders.feature#SCN-001`\n')
    (product / 'orders.feature').write_text(
        'Feature: Invoice\n# Workflows: W1\n# Requirements: FR-001\n'
        '# Contracts: invoice_total\n# Gate: orders\nScenario Outline: SCN-001 Invoice total\n'
        ' Given <quantity> units at 3000 cents and a 500 cent discount\n'
        ' When invoiced\n Then the total is <total> cents\n'
        ' Examples:\n | quantity | total |\n | 2 | 5500 |\n | 3 | 8500 |\n')
    (product / 'tests/test_domain.py').write_text(
        'import pytest\nfrom orders import invoice_total\n'
        '@pytest.mark.parametrize("n,expected", [(2,5500), (3,8500)], ids=["two","three"])\n'
        'def test_invoice_total(n,expected):\n    assert invoice_total(3000,n,500)==expected\n')
    cases = [CASE + '[two]', CASE + '[three]']
    _plan(product, [dict(id='orders', area='business', command='scripts/verify-orders', requiredTests=cases)])
    with (product / PLAN).open('a') as stream:
        for case in cases:
            stream.write(f'- BDD case: `SCN-001` → `{case}`\n')
    return cases


@pytest.mark.parametrize('indent', ['    ', '\t'])
def test_indented_bdd_example_does_not_select_a_case(product, indent):
    plan = product / PLAN
    example = f'Example:\n\n{indent}- BDD case: `SCN-001` → `{CASE}`\n\n'
    plan.write_text(example + plan.read_text())
    assert scaffold.load_product_check_plan(product, PLAN)['scenarios'] == []
    cases = _scenario(product)
    plan.write_text(example + plan.read_text())
    assert [item['case'] for item in scaffold.load_product_check_plan(product, PLAN)['scenarios']] == cases


@pytest.mark.parametrize('marker', ['*', '+'])
def test_bdd_plan_list_markers_preserve_scenario_selection(product, marker):
    cases = _scenario(product)
    plan = product / PLAN
    active = plan.read_text().replace('- BDD case:', f'{marker} BDD case:')
    example = f'\n```markdown\n{marker} BDD case: `SCN-999` → `{CASE}`\n```\n'
    plan.write_text(active + example)
    result, receipt = _check(product)
    assert result['ok']
    assert [item['case'] for item in receipt['scenarios']] == cases
    plan.write_text(active.replace('SCN-001', 'SCN-999'))
    with pytest.raises(ValueError, match='unresolved BDD scenario: SCN-999'):
        scaffold.load_product_check_plan(product, PLAN)


@pytest.mark.parametrize('attempts,expected', [
    (['><failure/></testcase>', '/>'], 'failed'),
    (['/>', '><failure/></testcase>'], 'failed'),
    (['/>', '/>'], 'error'),
    ([' status="unknown"/>'], 'unknown'),
    ([' result="inconclusive"/>'], 'unknown'),
])
def test_invalid_junit_cannot_report_scenario_success(product, attempts, expected):
    first, second = _scenario(product)
    payload = '<testsuite>' + ''.join(
        '<testcase classname="tests.test_domain" name="test_invoice_total[two]"' + attempt
        for attempt in attempts
    ) + '<testcase classname="tests.test_domain" name="test_invoice_total[three]"/></testsuite>'
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(payload) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed'
    assert [item['execution'] for item in receipt['scenarios']] == [expected, 'passed']
    if expected == 'unknown':
        assert receipt['testcases'][0] == dict(id=first, status='unknown')
        assert receipt['executedCaseIds'] == [second]


def test_scenario_evidence_uses_expanded_identifiers_and_preserves_acceptance_boundary(product):
    cases = _scenario(product)
    result, record = _check(product)
    assert result['ok'] and record['executedCaseIds'] == cases
    assert [item['case'] for item in record['scenarios']] == cases
    assert all(item['execution'] == 'passed' and item['scenario'] == 'SCN-001'
               and item['acceptance'] == 'not_evaluated' for item in record['scenarios'])
    (product / 'tests/test_domain.py').write_text((product / 'tests/test_domain.py').read_text()
        .replace('8500', '8400'))
    result, record = _check(product)
    assert not result['ok']
    assert [item['execution'] for item in record['scenarios']] == ['passed', 'failed']
    assert not record['qualification']


@pytest.mark.parametrize('fault', ['unknown', 'unselected', 'wrong-gate', 'stale-feature', 'duplicate', 'broken'])
def test_scenario_selection_must_resolve_before_running(product, fault):
    _scenario(product)
    plan = product / PLAN
    text = plan.read_text()
    if fault == 'unknown': text = text.replace('SCN-001', 'SCN-002')
    if fault == 'unselected': text = text.replace('[two]`', '[none]`')
    if fault == 'wrong-gate': text = text.replace('"orders"', '"another"')
    if fault == 'stale-feature': (product / 'orders.feature').unlink()
    if fault == 'duplicate': text += text.splitlines()[-1] + '\n'
    if fault == 'broken': text = text.replace('→', '')
    plan.write_text(text)
    with pytest.raises(ValueError):
        scaffold.run_product_checks(product, PLAN)
    assert not (product / '.cadence/out/product-checks').exists()


def test_scenario_evidence_rejects_feature_changes_during_run(product):
    _scenario(product)
    path = product / 'scripts/verify-orders'
    path.write_text(path.read_text().replace('set -euo pipefail', 'set -euo pipefail\necho "# changed" >> orders.feature'))
    result, record = _check(product)
    assert not result['ok'] and 'scenario sources changed' in record['problem']


@pytest.mark.parametrize('tag', ['flakyFailure', 'flakyError', 'rerunFailure', 'rerunError'])
def test_hidden_failed_attempt_prevents_a_green_junit_result(product, tag):
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(_xml('<' + tag + '/>')) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and 'failed attempt' in receipt['problem']
    assert receipt['testcases'][0]['status'] in ('failed', 'error')


def test_status_shows_selected_examples_without_claiming_an_execution(product, capsys):
    from dasops.tasks import print_status
    cases = _scenario(product)
    print_status(product, 'orders')
    output = capsys.readouterr().out
    assert all(f'Planned SCN-001 → {case}' in output for case in cases)
    assert 'acceptance qualification are not evaluated' in output
    assert 'No release permission is inferred' in output


def test_status_reports_only_the_latest_local_attempt_for_the_same_plan(product, capsys):
    from dasops.tasks import print_status
    _scenario(product)
    def status():
        print_status(product, 'orders')
        return capsys.readouterr().out
    assert 'No matching execution receipt' in status()
    _, first = _check(product)
    assert 'orders: passed' in status()
    (product / 'orders.py').write_text('def invoice_total(*args): return 0\n')
    _, last = _check(product)
    output = status()
    assert 'orders: failed' in output and last['receiptPath'] in output
    assert first['receiptPath'] not in output and 'acceptance: not_evaluated' in output
    with (product / PLAN).open('a') as stream:
        stream.write('Changed plan\n')
    assert 'No matching execution receipt' in status()


def test_finite_game_rule_through_real_product_command(product):
    """Standard 1.5.0-beta.2 Game GS-21/22, GA-01. No human quality claim."""
    # Take one or two tokens. Taking the last wins once. An illegal move must
    # preserve both the turn and the balance. The terminal ignores more moves.
    (product / 'take.py').write_text(
        'import sys\n'
        'tokens, turn = 4, 1\n'
        'for raw in sys.stdin:\n'
        '    move = int(raw)\n'
        '    if move not in (1, 2) or move > tokens:\n'
        '        print("illegal", tokens, turn)\n'
        '        continue\n'
        '    tokens -= move\n'
        '    if tokens == 0:\n'
        '        print("won", turn, tokens)\n'
        '        break\n'
        '    turn = 3 - turn\n'
        '    print("next", tokens, turn)\n')
    (product / 'tests/test_game.py').write_text(
        'import subprocess, sys\n'
        'def test_terminal():\n'
        '    result = subprocess.run([sys.executable, "take.py"], text=True, check=True,\n'
        '        input="0\\n2\\n1\\n2\\n1\\n1\\n", capture_output=True, timeout=5)\n'
        '    print(result.stdout)\n'
        '    assert result.stdout.splitlines() == ["illegal 4 1", "next 2 2", "next 1 1",\n'
        '                                          "illegal 1 1", "won 1 0"]\n')
    (product / 'docs').mkdir()
    (product / 'docs/master_doc.md').write_text(
        'DAS 1.5.0-beta.2 Game GS-21, GS-22 / GA-01 (terminal only)\n'
        '###### Workflow W1 — Take the last token\n- **FR-001**: win once\n'
        '  - **BDD scenarios**: `SCN-001` → `take.feature#SCN-001`\n')
    (product / 'take.feature').write_text(
        'Feature: Take tokens\n# Workflows: W1\n# Requirements: FR-001\n'
        '# Contracts: stdin/stdout\n# Gate: game\nScenario: SCN-001 Last token wins\n'
        ' Given four tokens\n When the moves are 0,2,1,2,1,1\n Then player one wins exactly once\n')
    cmd = 'scripts/verify-game'
    case = 'tests.test_game::test_terminal'
    check = dict(id='game', area='game', command=cmd, requiredTests=[case])
    _plan(product, [check])
    with (product / PLAN).open('a') as stream:
        stream.write(f'- BDD case: `SCN-001` → `{case}`\n')
    with pytest.raises(ValueError, match='regular input file required'):
        scaffold.run_product_checks(product, PLAN)
    _script(product, 'import os, sys\nos.execv(sys.executable, [sys.executable, "-m", "pytest", '
            '"-q", "-s", "-p", "no:cacheprovider", "--junitxml=" + os.environ["DAS_TEST_REPORT"], '
            '"tests/test_game.py"])\n', 'verify-game')
    _git(product, 'add', '.')
    _git(product, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
         'commit', '-qm', 'finite Game adoption')
    good, first = _check(product)
    assert good['ok'] and first['area'] == 'game' and not first['sourceDirty']
    assert first['scenarios'][0]['execution'] == 'passed'
    assert 'won 1 0' in (product / first['stdoutPath']).read_text()
    game = product / 'take.py'
    original = game.read_text()
    game.write_text(original.replace('print("won", turn', 'print("won", 3 - turn'))
    rejected, failed = _check(product)
    assert not rejected['ok'] and failed['scenarios'][0]['execution'] == 'failed'
    assert 'won 2 0' in (product / failed['stdoutPath']).read_text()
    game.write_text(original)
    # A product asking for further evidence cannot use this functional test
    # to discharge an unexecuted review. No simulated approval is supplied.
    check['requiredTests'].append('reviews::playtest')
    _plan(product, [check])
    missing, receipt = _check(product)
    assert not missing['ok'] and 'required testcase missing: reviews::playtest' in receipt['problem']


@pytest.mark.parametrize('disabled', [None, '0', '1'])
def test_product_check_respects_junit_disabled_total(product, disabled):
    suite = ET.fromstring(_xml())
    suite.set('tests', '1')
    if disabled is not None:
        suite.set('disabled', disabled)
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(ET.tostring(suite, encoding='unicode')) + ')\n')
    result, receipt = _check(product)
    assert receipt['exitCode'] == 0
    if disabled == '1':
        assert not result['ok'] and receipt['status'] == 'failed' and 'disabled' in receipt['problem']
        assert receipt['executedCaseIds'] == []
        assert receipt['testcases'] == [dict(id=CASE, status='unknown')]
    else:
        assert result['ok'] and receipt['status'] == 'passed' and receipt['executedCaseIds'] == [CASE]


def test_disabled_total_does_not_erase_other_suite_results(tmp_path):
    report = tmp_path / 'junit.xml'
    report.write_text('<testsuites>' + _xml() +
                      '<testsuite disabled="1"><testcase classname="db" name="save"/>'
                      '<testcase classname="db" name="load"><failure/></testcase></testsuite></testsuites>')
    result = scaffold.read_product_test_report(report, [CASE, 'db::save'])
    assert 'JUnit disabled count differs from testcase nodes' in result['problems']
    assert result['executedCaseIds'] == [CASE, 'db::load']
    assert [case['status'] for case in result['testcases']] == ['passed', 'unknown', 'failed']


@pytest.mark.parametrize('total,detail,expected', [
    ('failures="1"', 'status="failed"/>', 'failed'),
    ('errors="1"', 'result="error"/>', 'error'),
    ('failures="1"', 'status="failed"><failure/></testcase>', 'failed'),
    ('failures="0"', '><flakyFailure/></testcase>', 'failed'),
])
def test_junit_matching_totals_preserve_other_passes(product, total, detail, expected):
    cases = _scenario(product)
    payload = (f'<testsuite tests="2" {total}>'
               f'<testcase classname="tests.test_domain" name="test_invoice_total[two]" {detail}'
               '<testcase classname="tests.test_domain" name="test_invoice_total[three]"/></testsuite>')
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(payload) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed'
    assert 'count differs' not in receipt['problem']
    assert receipt['executedCaseIds'] == cases
    assert [s['execution'] for s in receipt['scenarios']] == [expected, 'passed']


@pytest.mark.parametrize('total', ['skipped="1"', 'failures="1"', 'errors="1"', 'tests="0"'])
def test_conflicting_totals_cannot_mark_a_case_or_scenario_passed(product, total):
    first, second = _scenario(product)
    payload = (f'<testsuites><testsuite {total}>'
               '<testcase classname="tests.test_domain" name="test_invoice_total[two]"/></testsuite>'
               '<testsuite><testcase classname="tests.test_domain" name="test_invoice_total[three]"/>'
               '</testsuite></testsuites>')
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(payload) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed' and receipt['exitCode'] == 0
    assert receipt['testcases'] == [dict(id=first, status='unknown'), dict(id=second, status='passed')]
    assert receipt['executedCaseIds'] == [second]
    assert [s['execution'] for s in receipt['scenarios']] == ['unknown', 'passed']
    assert all(s['acceptance'] == 'not_evaluated' for s in receipt['scenarios'])


@pytest.mark.parametrize('detail,skipped', [
    ('status="notrun"><skipped/></testcase>', 1),
    ('status="notrun" result="skipped"/>', 1),
    ('status="skipped" result="notrun"><skipped/></testcase>', 1),
    ('status="notrun"><skipped/></testcase>', 0),
])
def test_junit_reported_skip_survives_not_run_status(product, detail, skipped):
    first, second = _scenario(product)
    payload = (f'<testsuite tests="2" skipped="{skipped}">'
               f'<testcase classname="tests.test_domain" name="test_invoice_total[two]" {detail}'
               '<testcase classname="tests.test_domain" name="test_invoice_total[three]"/></testsuite>')
    _script(product, 'import os\nfrom pathlib import Path\nPath(os.environ["DAS_TEST_REPORT"]).write_text('
            + repr(payload) + ')\n')
    result, receipt = _check(product)
    assert not result['ok'] and receipt['status'] == 'failed'
    assert 'required testcase skipped: ' + first in receipt['problem']
    assert ('JUnit skipped count differs' in receipt['problem']) == (skipped == 0)
    assert receipt['executedCaseIds'] == ([second] if skipped else [])
    assert [s['execution'] for s in receipt['scenarios']] == ['not_run', 'passed' if skipped else 'unknown']
