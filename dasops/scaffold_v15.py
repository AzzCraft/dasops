"""Finite 1.5 scaffold, local Suite inputs and installed-runtime checks.

This file is also copied into generated products. It has no protected-state or
service dependency. Native execution remains Cadence's responsibility.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry

EDITION = '1.5.0-beta.2'
SUPPORTED_EDITIONS = ('1.5.0-beta.1', EDITION)
STATE = '.dasops-scaffold.json'
SUITE_FILES = ('suite_lock.json', 'suite.tooling_lock.json', 'suite_version_closure.json')
SCHEMAS = {'suite_lock.json': 'suite_lock.schema.json',
           'suite.tooling_lock.json': 'tooling_lock.schema.json',
           'suite_version_closure.json': 'suite_version_closure.schema.json',
           'tooling_lock.json': 'tooling_lock.schema.json',
           'local_extension_manifest.json': 'local_extension_manifest.schema.json'}
DOCUMENT_PATHS = {
    'master_doc': ('docs/master_doc.md',),
    'ui_spec': ('docs/ui_spec.md', 'docs/ui_spec_appendix.md'),
    'headless_surface_note': ('docs/headless_surface_note.md',),
    'context_pack': ('docs/context_pack.md', 'docs/context-pack.md'),
}
VENDOR = 'vendor/cadence/cadence-oss'
CHANGE_TEMPLATES = ('master_doc_delta.md', 'contracts_plan.md', 'verification_plan.md', 'tasks.md')
ENTRY_FILES = ('STANDARD_REF.md', '.dasops_product_repo', 'openspec/config.yaml',
               'openspec/schemas/das-standard/schema.yaml', 'scripts/das_scaffold.py',
               'scripts/verify', 'scripts/install_cadence_vendor.sh', 'cadencew')
PRODUCT_PLAN_LIMIT = 256 * 1024
PRODUCT_REPORT_LIMIT = 8 * 1024 * 1024
PRODUCT_CHECK_LIMIT = 64
PRODUCT_CASE_LIMIT = 10000


class PublicationRecoveryRequired(RuntimeError):
    """A concurrent filesystem conflict left data requiring explicit recovery."""



def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def read(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'regular input file required: {path.name}')
    return path.read_bytes()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def load(path):
    return json.loads(read(path), object_pairs_hook=_pairs)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def local(root, ref):
    """Resolve only product-local references; never fetch a remote schema/ref."""
    uri = ref.get('uri') if isinstance(ref, dict) else ref
    if not isinstance(uri, str) or not uri or Path(uri).is_absolute() or '..' in Path(uri).parts:
        raise ValueError('relative local path required')
    path = Path(root) / uri
    if not path.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError('local reference escapes its root')
    if any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(Path(root))):
        raise ValueError('linked local reference is unsupported')
    return path


def schema_check(value, schema_path, schema=None):
    if schema is None: schema = load(schema_path)
    Draft202012Validator.check_schema(schema)
    checker = FormatChecker()
    if "date-time" not in checker.checkers:
        raise ValueError("missing date-time checker; install rfc3339-validator from requirements.txt")
    errors = list(Draft202012Validator(schema, registry=Registry(), format_checker=checker).iter_errors(value))
    if errors: raise ValueError(schema_path.name + ': ' + errors[0].message)


def file_ref(path):
    return dict(kind='file', uri=path, pinType='manifest', pinValue=path, floating=False)


def check_extension_manifest(data, schema_path, schema=None, *, edition=EDITION):
    value = json.loads(data, object_pairs_hook=_pairs)
    if edition not in SUPPORTED_EDITIONS or not isinstance(value, dict) or value.get('standardManifestVersion') != edition:
        raise ValueError('extension manifest edition differs')
    schema_check(value, schema_path, schema)
    if any(identifier == 'org.example.project' or identifier.startswith('org.example.project.')
           for item in value['extensions'] for identifier in (item['name'], item['namespace'])):
        raise ValueError('example extension is not a project fact')


def _plan_command(change_id):
    return f'./scripts/verify --verification-plan openspec/changes/{change_id}/verification_plan.md'


def _adapt_verify_guidance(staged):
    for name, old_claim in (
        ('AGENTS.override.md', '`./scripts/verify` enforces these rules; if it fails, fix the layout.'),
        ('docs/policies/AGENT_OPERATING_MODEL.md', '`./scripts/verify` includes a deterministic layout check and will fail the build if it finds stray files.'),
    ):
        guidance = staged/name
        guidance.write_text(guidance.read_text().replace(old_claim,
            '`./scripts/verify --scope scaffold` checks the generated structure. '
            'It does not scan for stray task plans or legacy delta folders. '
            'Review these path rules explicitly; a verify pass does not prove them.'))
    # Prompts and the launcher know the active change. Static examples use
    # their own change IDs, never the one used when creating this project.
    for name, example in (
        ('prompts/worker.md', '{{CHANGE_ID}}'), ('prompts/orchestrator.md', '{{CHANGE_ID}}'),
        ('scripts/run_worker_codex.sh', '$CHANGE_ID'), ('docs/guides/codex_multiworker.md', 'initial'),
        ('docs/guides/dont_blame_ai.md', 'your-change'), ('docs/policies/AGENT_OPERATING_MODEL.md', 'your-change'),
        ('AGENTS.override.md', 'your-change'), ('.codex/AGENTS.md', 'your-change'),
        ('CLAUDE.md', 'your-change'), ('BUILD_REQUIREMENTS.md', 'your-change'),
    ):
        guidance = staged/name
        text = guidance.read_text().replace('Run baseline: `./scripts/verify`', 'Run baseline: `./scripts/verify --scope scaffold`')
        guidance.write_text(re.sub(r'\./scripts/verify(?=[`"]|$)', _plan_command(example), text, flags=re.M))


def product_manual(template, document_paths, has_extensions, *, edition=EDITION):
    """Keep shared workflow guidance, with this product's paths and 1.5 commands."""
    before, marker, rest = template.partition('- System truth\n')
    _, change_marker, rest = rest.partition('- Change truth\n')
    shared, cadence_marker, _ = rest.partition('Section 5. Cadence integration\n')
    if not (marker and change_marker and cadence_marker):
        raise ValueError('product manual template sections are missing')
    shared = shared.replace('Inside the worktree:', (
        'Git does not copy the ignored Cadence runtime into a new worktree. '
        'Inside it, set `SUITE_ROOT` to the absolute path of the same synced Suite '
        'and run `./scripts/install_cadence_vendor.sh --from-suite "$SUITE_ROOT"` '
        'before starting the worker.'))
    shared = shared.replace('\n./scripts/verify\n', '\n' + _plan_command('add-login') + '\n')
    paths = [*document_paths, 'STANDARD_REF.md', 'tooling_lock.json']
    if has_extensions:
        paths.append('local_extension_manifest.json')
    return (before + marker + ''.join('  - `' + path + '`\n' for path in paths)
            + change_marker + shared + '''Section 5. Cadence integration

This product uses DAS Standard ''' + edition + ''' and fixed Suite sources.
The document list above reflects this project's actual inputs. Headless and
mixed surfaces require their Surface Note; L2 requires its Context Pack.
An extension manifest is present only when real local extensions were supplied.

Check the generated structure before installation, from the product root:

```bash
./scripts/verify --scope scaffold
```

A successful scaffold check may still report pending document fields, toolchain
differences or an uninstalled runtime. It is not full verification or approval.

Install the fixed Cadence runtime:

```bash
./scripts/install_cadence_vendor.sh --from-suite /path/to/validated-suite-workspace
```

Use the same selected Suite combination, with clean, locked modules synchronized
under its workspace. Installation reads Suite report's resolvedPath for the
selected module; it does not assume a sibling release directory or clone a tip.
The supported runtime path is Linux source building and requires Go, Git and
the declared Python dependencies. Source SHA, binary digest, version and resource
digests are checked. This installs the binary and selected resources, not a full
Cadence source checkout with its development verification scripts.

To replace an existing installation explicitly, add --force to the same command.
A failed build or replacement retains the prior installation; if automatic
restoration fails, the error identifies the preserved directory to recover.
The created project remains available when installation fails.

Inspect and run the installed binary:

```bash
./cadencew version --json
./cadencew doctor
./cadencew verify --profile dev
```

The wrapper checks the fixed binary and resources on each invocation and never
falls back to another cadence on PATH. Doctor may create .cadence/tmp. Native
verification writes evidence under .cadence/out; a core pass covers only its
implemented checks, not full DAS conformance.
Runtime reads and execution share the installation guard. Explicit --force
replacement waits for an active native command to finish. Linked vendor paths
are refused. A concurrent destination is preserved rather than overwritten;
resolve that conflict before restoring the previous installation named by the error.

Run the product checks selected by an explicit OpenSpec change plan:

```bash
./scripts/verify --verification-plan openspec/changes/your-change/verification_plan.md
```

The default full scope requires completed documents, matching locked toolchain
versions, the installed runtime and the explicitly selected verification plan.
Its unique das-product-checks JSON block must list actual executable product
scripts and non-empty requiredTests using JUnit classname::name identifiers.
The generated checks list is empty and cannot pass until the product author
selects real tests. Headless products use the same connection for business,
database or finite game tests; it does not automatically verify those domains.
The generated CI command selects the change requested during creation. If no
change was requested, replace its explicit your-change path before running CI.
When the delivery scope changes, update that selection to the approved plan.

Each script receives a fresh DAS_TEST_REPORT path and must write its native
JUnit XML there, for example with pytest --junitxml="$DAS_TEST_REPORT". A zero
exit code, an old report elsewhere or aggregate XML counters are insufficient.
The checker reads actual testcase nodes and refuses missing reports, zero tests,
duplicate cases, missing required cases, failures/errors and skipped required
cases. Reports, stdout, stderr and a result receipt remain in a new ignored
.cadence/out/product-checks directory, including after failure. Receipts bind
the selected plan and report digests and record Git revision/dirty observations.
These reports are supplied by the selected product scripts, not independently
collected protected evidence. They confer no release qualification.

UI and mixed products must select a frontend check whose command is exactly
scripts/verify-frontend. The generated frontend script exits 1 until real product
tests replace it; it does not perform visual comparisons or accept screenshot
files as proof. UI applicability comes from the actual document set,
independently of native ui.enabled. Headless products do not require that UI
command. Failed or unexecuted required checks cannot produce an overall full
pass. Creation and verification never grant adoption approval or qualification.

Replay interpretation (see [Cadence docs/REPLAY.md](https://github.com/AzzCraft/cadence-oss/blob/main/cadence-core/docs/REPLAY.md)):

- Output snapshot comparison checks recorded output bytes; it does not rerun business operations.
- Business replay requires the selected real operation, its inputs/state and checks of its new results.
- Model reruns require the chosen model/configuration and an actual new output assessment; matching snapshots do not prove this happened.
- Protected side-effect checks use the original authorized operation and its authoritative receipts/readback; ordinary JUnit does not replace them.
- Historical decision replay would recompute a decision from fixed historical facts and exact policy/verifier identities. This scaffold currently provides no dedicated entrypoint for that recomputation. Any such result must state its supported scope and does not authorize a current operation.

CI preparation:

The generated checkout uses fetch-depth: 0 so the locked C0 bootstrap commit
remains reachable. For an existing shallow checkout, fetch its missing history
with git fetch --unshallow origin; do not replace the lock's pin with HEAD.
Before enabling full CI, configure the workflow's Python and Git versions to
match tooling_lock.json, prepare the selected Suite workspace, and run the fixed
installer above on the runner. The ignored local vendor installation is not
included in a fresh checkout. Complete the documents and applicable product tests
as well, and pass the selected --verification-plan to the CI verify command.
The starter CI keeps full verification and will fail until these inputs are
ready; a scaffold-only check is not a replacement for that full gate.
''')


def verification_plan(template, document_paths, *, has_ui=None, edition=EDITION):
    before, entry_marker, rest = template.partition('## Verify entrypoints\n')
    _, boundary_marker, rest = rest.partition('## Boundary checks (fail fast)\n')
    strategy, evidence_marker, _ = rest.partition('## Evidence required in PR\n')
    if not (entry_marker and boundary_marker and evidence_marker):
        raise ValueError('verification plan template sections are missing')
    ui = bool(set(DOCUMENT_PATHS['ui_spec']) & set(document_paths)) if has_ui is None else has_ui
    guidance = '''
## Claims selected by this change

Use the selected Standard's `guides/domain-behavior-and-reuse.md` §§17–22
only for applicable claims. Link each claim to the actual version, independent
expected result, named case below and raw outcome. Examples:

- Component replacement phase, in-flight work and cleanup on failure (§17).
- Selected configuration and observed values (§18). Executed model or generated
  output, supported semantics, hand edits and consumer readback (§19).
- AI judgment used for acceptance, independent answers, preset criteria,
  every attempt and fallback (§20).
- One migration record covering conversion, writers, cutover, recovery point
  and readback after target writes (§§21–22).

These prompts add no automatic checks. Keep unverified combinations explicit.
''' if edition == '1.5.0-beta.2' else ''
    return (before + '## Canonical documents\n\n'
            + ''.join('- `' + path + '`\n' for path in document_paths)
            + guidance + '\n' + entry_marker + '''
| Area | Command | Notes |
|---|---|---|
| Structure | ./scripts/verify --scope scaffold | Structure and pending inputs only; not full verification |
| System | ./scripts/verify --verification-plan openspec/changes/your-change/verification_plan.md | Required full scope: completed documents, matching toolchain, fixed runtime and selected product tests |
'''
            + ('| Frontend | ./scripts/verify-frontend | Required by full for this UI/mixed product; replace the failing stub with real product tests |\n' if ui else '')
            + '''
## Selected product checks

Select this change plan explicitly with --verification-plan. Replace the empty
list below with the actual product checks; the empty list deliberately fails.
Each check needs a unique id, an area, a product-relative executable command and
non-empty requiredTests using the native JUnit classname::name identifiers.
The same case or command must not be selected twice. Business, database and
finite game checks use this same interface when selected by the product plan.

```das-product-checks
{"schemaVersion": 1, "checks": []}
```

For example, an individual check can be
`{"id":"orders","area":"business","command":"scripts/verify-orders","requiredTests":["tests.test_orders::test_refund_total"]}`.
The script must execute the real tests and write native JUnit XML to the fresh
DAS_TEST_REPORT path, for example `python -m pytest --junitxml="$DAS_TEST_REPORT" tests/test_orders.py`.
An exit code alone is insufficient. Missing/empty reports, duplicate cases,
failure/error nodes, missing required cases and skipped required cases fail.
Reports and stdout/stderr remain under .cadence/out/product-checks with plan and
report digests, executed case IDs and Git revision/dirty observations.
The product supplies these reports. Independent collection and acceptance are separate.

## Scenario selection

First confirm the rule, an example and its independently derived expected result.
Keep unresolved questions visible. In the Master, link each selected scenario under
its FR to a local .feature file and its optional matching ID fragment. Record both
Workflows and Requirements, Contracts and Gate before the scenario in Appendix J
format. The gate names the check ID. Map each expanded required JUnit case in
this plan outside fenced examples. One example follows.

```markdown
- BDD case: `SCN-001` → `tests.test_orders::test_refund_total`
```

Use one row per selected variant. Missing mappings leave coverage unknown.
Read the check receipt for execution and the authorized decision for acceptance.
Keep the six-column task table. Document an explicit choice to omit an optional
method separately from missing applicability facts.

See [Cadence docs/REPLAY.md](https://github.com/AzzCraft/cadence-oss/blob/main/cadence-core/docs/REPLAY.md):
output snapshot comparison checks recorded bytes; business replay must execute
the real operation; model reruns must run the selected model and assess new
output; protected side-effect checks require authoritative operation receipts
and readback. A snapshot comparison cannot be reported as a business rerun.
Historical decision replay requires fixed historical facts and exact
policy/verifier identities. This scaffold currently provides no dedicated
entrypoint for that recomputation; an implementation must state its actual
supported scope. Recomputing a historical decision does not authorize a current
operation.
'''
            + ('For this UI/mixed product, include area `frontend` with command `scripts/verify-frontend` and its actual required UI test IDs.\n' if ui else '')
            + '\n' + boundary_marker + strategy + evidence_marker + '''
- Record the exact commands, exit codes, scope, source/runtime identities and retained output paths.
- List pending inputs and checks that failed or were not run; a scaffold pass is not a full pass.
'''
            + ('- Record the actual UI test results. Screenshots or visual baselines are required only when the product test plan specifies them; file presence alone does not verify UI behavior.\n' if ui else '')
            + '- These checks do not grant adoption approval or reference qualification.\n')


def git(root, *args):
    proc = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, timeout=30)
    if proc.returncode:
        raise ValueError('Git input check failed: ' + proc.stderr.strip())
    return proc.stdout.strip()


def observe_toolchain():
    """Observe the tools this interpreter and the scaffold actually invoke."""
    if sys.version_info < (3, 10):
        raise ValueError('scaffold requires Python 3.10 or later')
    try:
        result = subprocess.run(['git', '--version'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('cannot observe Git version') from exc
    # Normalize known packaging suffixes, retaining release-candidate identity.
    match = re.fullmatch(r'git version (\d+\.\d+\.\d+(?:\.rc\d+)?)(?:\.windows\.\d+| \(Apple Git-[\w.]+\))?', result.stdout.strip())
    if result.returncode or not match:
        raise ValueError('cannot parse Git version')
    version = match[1]
    if tuple(map(int, version.split('.')[:3])) < (2, 30, 0):
        raise ValueError('scaffold requires Git 2.30 or later')
    return [dict(name='python3', version=platform.python_version()), dict(name='git', version=version)]


def check_toolchain(expected):
    result = dict(expected=expected, observed=[], problems=[])
    try:
        result['observed'] = observe_toolchain()
        if (not isinstance(expected, list) or len(expected) != 2
                or not all(isinstance(item, dict) for item in expected)
                or {item.get('name') for item in expected} != {'python3', 'git'}):
            raise ValueError('product toolchain must pin Python and Git exactly once')
        pins = {item['name']: item.get('version') for item in expected}
        for item in result['observed']:
            if pins[item['name']] != item['version']:
                result['problems'].append('toolchain '+item['name']+': expected '+str(pins[item['name']])+', observed '+item['version'])
    except ValueError as exc:
        result['problems'].append(str(exc))
    return result


def suite_inputs(suite):
    suite = Path(suite).expanduser().resolve()
    if git(suite, 'status', '--porcelain'):
        raise ValueError('Suite workspace must be clean')
    # Select Suite code explicitly, retain this interpreter's declared dependencies.
    program = ('import sys,json;sys.path[0]=sys.argv[1];'
               'from pathlib import Path;from dassuite.report import generate_report;'
               'print(json.dumps(generate_report(Path(sys.argv[1]),enforce_workspace=True)))')
    environment=dict(os.environ);environment.pop('PYTHONPATH',None)
    proc = subprocess.run([sys.executable, '-B', '-c', program, str(suite)],
                          cwd=suite,env=environment,capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise ValueError('Suite report failed: ' + proc.stderr.strip())
    report = json.loads(proc.stdout)
    if report['issues']:
        raise ValueError('Suite workspace: ' + '; '.join(report['issues']))
    if git(suite, 'status', '--porcelain'):
        raise ValueError('Suite workspace must be clean')
    modules = {m['id']: m for m in report['modules']}
    if set(modules) != {'das-standard', 'dasops', 'cadence-oss'}:
        raise ValueError('expected the three public OSS modules')
    for m in modules.values():
        if m['state'] != 'present_locked_match' or m['currentHead'] != m['expectedPinValue']:
            raise ValueError('Suite module is not fixed: ' + m['id'])
    return suite, {k: Path(v['resolvedPath']) for k, v in modules.items()}, report


def source_snapshot(root, paths, revision):
    """Read selected Git files once and bind those bytes to the selected commit."""
    result = {}
    tree = git(root, 'ls-tree', '-r', '-z', revision, '--', *paths)
    for row in tree.split('\0'):
        if not row: continue
        info, name = row.split('\t', 1)
        mode, kind, expected = info.split()
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ValueError('regular source file required: ' + name)
        data = read(local(root, name))
        # This is Git's object identifier, not a cryptographic trust decision.
        blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data, usedforsecurity=False).hexdigest()
        if blob != expected: raise ValueError('source changed from selected commit: ' + name)
        result[name] = (data, int(mode, 8) & 0o777)
    if not result: raise ValueError('selected source files missing')
    return result


def write_snapshot(root, files):
    for name, (data, mode) in files.items():
        target = local(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)


def code_identity(factory, resources, revision):
    """Bind loaded code AND templates to the fixed Suite factory, including wheels."""
    actual = Path(__file__).resolve().parent
    observed = {}; templates = {}
    files = source_snapshot(factory, ['dasops', 'templates'], revision)
    for name, (data, mode) in files.items():
        path = Path(name)
        if path.parts[0] == 'templates':
            target = local(resources, name)
            if path.parts[:2] == ('templates', 'das-product'):
                templates[str(path.relative_to('templates/das-product'))] = (data, mode)
        elif path.suffix in ('.py', '.json', '.sql'):
            target = local(actual, str(path.relative_to('dasops')))
        else: continue
        if read(target) != data:
            raise ValueError('executing factory code/resources differ from Suite: ' + name)
        observed[name] = digest(data)
    return digest(json.dumps(observed, sort_keys=True).encode()), templates, files['dasops/scaffold_v15.py'][0]


def metadata(text):
    result = {}
    control_level = None
    lines = document_prose(text).splitlines()
    for index, line in enumerate(lines):
        heading = re.match(r'^(#{1,6})\s+(.+)', line)
        if heading:
            if 'document control' in heading[2].lower(): control_level = len(heading[1])
            elif control_level is not None and len(heading[1]) <= control_level: break
        if control_level is None: continue
        # A bullet containing a code/path value and "(recommended: ...)" is
        # guidance, not another named metadata field.
        match = re.match(r'^\s*-\s+([^:`]+):\s*(.+)', line.replace('**', ''))
        if match:
            key = re.sub(r'\s*\([^)]*\)', '', match[1].rstrip(':')).strip()
            value = re.sub(r'^\([^)]*\):\s*', '', match[2].strip())
            if key == 'Approved design baseline':
                # The locator can follow an inline version on the same line.
                following = lines[index + 1].strip() if index + 1 < len(lines) else ''
                if value.count('`') % 2 or (following and not re.match(r'(?:[-+*]|#{1,6})\s|---+$', following)):
                    raise ValueError('Approved design baseline must occupy one line')
                value = value.removesuffix('(Identify the source, fixed version and location on one line, '
                                           'including approved alternatives to Figma or a prototype.)')
                value = value.replace('`', '').strip()
            elif value.startswith('`'):
                value = value.split('`')[1]
            if key in result and result[key] != value:
                raise ValueError('ambiguous document metadata: ' + key)
            result[key] = value
    return result


def headings(text):
    return [line.strip() for line in document_prose(text).splitlines() if re.match(r'^#{1,6}\s+', line)]


def author_section(entry, source):
    text = source.decode('utf-8')
    if entry['templateKind'] == 'canonical_full': return text
    rows = text.splitlines(keepends=True); selected = []; level = None
    for line in rows:
        h = re.match(r'^(#{1,6})\s+(.+)', line)
        if h:
            slug = re.sub(r'[^\w\- ]', '', h[2].strip().lower()).replace(' ', '-')
            if level is not None and len(h[1]) <= level: break
            if slug == entry['sectionAnchor']: level = len(h[1])
        if level is not None: selected.append(line)
    if not selected: raise ValueError('template section not found')
    return ''.join(selected)


# Match the opening name on this line, then read complete tags across lines.
_HTML_CODE_START = re.compile(r'<(pre|code)(?=\s|>|$)', re.IGNORECASE)
_HTML_EXAMPLE_TOKEN = re.compile(
    r'<!--.*?(?:-->|\Z)'  # A closing tag in a comment is just text.
    r'|</(pre|code)\s*>'
    r"""|<([a-z][\w:-]*)(?=[\s>])(?:[^<>"']|"[^"]*"|'[^']*')*>""",
    re.IGNORECASE | re.DOTALL,
)


def _html_example_end(source, start, tag):
    """Skip nested examples of the same kind, including their quoted attributes."""
    depth = 0
    for token in _HTML_EXAMPLE_TOKEN.finditer(source, start):
        closing, opening = token.groups()
        if opening and opening.lower() == tag:
            depth += 1
        elif closing and closing.lower() == tag:
            depth -= 1
            if depth == 0:
                return token.end()
    return len(source)


def document_prose(text, *, product_blocks=None):
    """Visible Markdown for metadata, headings, pending fields and references."""
    rows=[];fence=None;code=None
    block_start = None
    lines = text.splitlines()
    source = '\n'.join(lines)
    offset = hidden_until = 0
    for row, line in enumerate(lines):
        start = offset
        offset += len(line) + 1
        mark=re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$',line)
        if fence is not None:
            if mark and mark[1][0]==fence[0] and len(mark[1])>=len(fence) and not mark[2].strip():
                if block_start is not None:
                    product_blocks.append('\n'.join(lines[block_start:row]))
                    block_start = None
                fence=None
            continue
        if not line.strip():
            code = None  # Inline code cannot span a paragraph break.
        if hidden_until <= start and code is None and mark:
            if product_blocks is not None and line.rstrip(' \t') == '```das-product-checks':
                block_start = row + 1
            fence=mark[1];continue
        visible=[];index=max(0, hidden_until - start)
        while index < len(line):
            if code is None and line.startswith(('\\\\', '\\`'), index):
                visible.append(line[index:index+2]);index+=2
            elif line[index]=='`':
                end=index+1
                while end<len(line) and line[end]=='`':end+=1
                token=line[index:end]
                if code == token:code=None
                elif code is None:
                    remaining = source[start + end:]
                    if re.search(r'(?<!`)'+re.escape(token)+r'(?!`)',remaining):code=token
                visible.append(token);index=end
            elif code is None and line.startswith('<!--',index):
                end = source.find('-->', start + index + 4)
                hidden_until = len(source) if end < 0 else end + 3
                index = hidden_until - start
            elif code is None and line[index] == '<' and (tag := _HTML_CODE_START.match(line, index)):
                hidden_until = _html_example_end(source, start + index, tag[1].lower())
                index = hidden_until - start
            else:
                visible.append(line[index]);index+=1
        rows.append(''.join(visible))
    if block_start is not None:
        raise ValueError('verification plan requires exactly one complete das-product-checks JSON block')
    return '\n'.join(rows)


def document_references(text):
    """Read whole local paths from prose/code spans and Markdown link targets."""
    text = document_prose(text)
    # Canonical templates include recommended filenames beside unfilled fields.
    # Those examples are not selected project references.
    text = re.sub(r'\(recommended:\s*`[^`\n]+`\)', '', text, flags=re.I)
    paths = []
    def link(match):
        # Labels do not establish a reference to a different link destination.
        target = match[1].strip()
        if target: paths.append(target.split()[0].strip('<>'))
        return ' '
    text = re.sub(r'!?\[[^\]\n]*\]\(([^)\n]*)\)', link, text)
    paths.extend(re.findall(r'''(?<![\w./%+~:-])(?:(?:\./)*docs/[^\s`<>()\[\]"',;*]+|local_extension_manifest\.json[^\s`<>()\[\]"',;*]*)''', text))
    return {normalize_document_path(path.rstrip('.:!').split('#', 1)[0]) for path in paths}


def normalize_document_path(value):
    while value.startswith('./'):
        value=value[2:]
    return value


def select_document_path(kind, master_refs, fields=None):
    choices = set(DOCUMENT_PATHS[kind]) & master_refs
    declared = (fields or {}).get('Canonical doc path')
    if declared:
        declared = normalize_document_path(declared)
        if declared not in DOCUMENT_PATHS[kind] or declared not in choices:
            raise ValueError(kind + ': declared path must be supported and referenced by Master')
        return declared
    if len(choices) != 1:
        raise ValueError('Master must reference exactly one supported path for ' + kind + ': ' + ', '.join(DOCUMENT_PATHS[kind]))
    return next(iter(choices))


# Appendix C records are conditional. Supplying one field selects the record,
# not every other optional capability in the template.
_DEPLOYMENT = {'IMAGE_OR_ARTIFACT', 'SAME_ARTIFACT_OR_REBUILD', 'EXPAND_CONTRACT_STRATEGY', 'LINKS'}
API_FIELDS = {'PATH_OR_URL', 'AUTH_SCHEME', 'API_PURPOSE', 'API_OWNER'}
_MIGRATION = {'DATES_OR_VERSIONS', 'EXPAND_CONTRACT_STEPS', 'CONSUMER_UPGRADE_PLAN'}
_MASTER_RECORDS = (
    API_FIELDS, _MIGRATION,
    {'FX_001_PATH', 'FX_001_CHECKS'},
    {'JOB_NAME', 'CANONICAL_STATES', 'FROM', 'TO', 'CONDITION',
     'IDEMPOTENCY_KEYS_DEDUP_WINDOW_CONFLICT_POLICY_REPLAY', 'BEST_EFFORT_OR_GUARANTEED', 'STABLE_CODES'},
    {'FX_002_PATH', 'FX_002_CHECKS'},
    {'EVENT_NAME', 'EVENT_SCHEMA_ID', 'EVENT_PRODUCER', 'COMPONENTS', 'WINDOW'},
    {'COMMAND_NAME', 'COMMAND_SCHEMA_ID', 'COMMAND_ISSUER', 'COMMAND_HANDLER'},
    {'VENDOR', 'VENDOR_PURPOSE', 'API_OR_SCHEMA_OR_WEBHOOK', 'METHOD', 'LIMITS',
     'PII_OR_RETENTION', 'SLA', 'FALLBACK', 'VENDOR_OWNER', 'STUB_OR_SNAPSHOT_OR_LIVE'},
    {'JOB_ENVELOPE_ID', 'SCHEMA_REF'},
    {'PERMISSIONS_OWNER', 'PERMISSIONS_PATH'},
    {'ROUTES_OWNER', 'ROUTES_PATH'},
    {'FEATURE_FLAGS_OWNER', 'FEATURE_FLAGS_PATH', 'FEATURE_FLAGS_STABILITY',
     'ID-FEATURE-FLAGS_REFERENCE', 'FLAGS_POLICY'},
    {'JOB_TYPES_OWNER', 'JOB_TYPES_PATH'},
    {'METRICS_OWNER', 'METRICS_PATH', 'METRICS_STABILITY'},
    {'MODELS_OWNER', 'MODELS_PATH', 'MODELS_STABILITY'},
    {'PROMPTS_OWNER', 'PROMPTS_PATH', 'PROMPTS_STABILITY'},
)


def master_pending(pending, available, unfilled, level, public_api, breaking):
    """Apply the same Appendix C conditions to authors and imported documents."""
    supplied = available - unfilled
    required = set()
    for record in _MASTER_RECORDS:
        if not record.isdisjoint(supplied):
            required.update(record)
    if public_api.strip().lower() in ('y', 'yes', 'true'):
        required.update(API_FIELDS)
    if breaking.strip().lower() in ('y', 'yes', 'true'):
        required.update(_MIGRATION)
    if level == 'L0':
        pending = pending - _DEPLOYMENT
        required.discard('FLAGS_POLICY')
    elif level in ('L1', 'L2'):
        required.update(_DEPLOYMENT)
        if 'EVENT_NAME' in supplied:
            required.add('STRATEGY')
    return pending | (required & available & unfilled)


def _master_section(text, number):
    heading = re.search(r'^(#{1,6})[ \t]+' + re.escape(number) + r'[ \t].*$', text, re.M)
    if not heading:
        return ''
    boundary = r'^#{1,%d}[ \t]' % len(heading[1])
    return re.split(boundary, text[heading.end():], maxsplit=1, flags=re.M)[0]


_MASTER_BULLET = r'^[ \t]*[-+*][ \t]+'


def _master_bullets(text):
    """Read Appendix C fields with either a plain or a bold label."""
    for label, value in re.findall(_MASTER_BULLET + r'([^:\n]+):(?:\*\*|__)?[ \t]*(.*)$', text, re.M):
        yield label.strip('*_ \t'), value


def _master_value(entry):
    return entry.replace('**', '').replace('__', '').strip('` \t')


def _master_rows(text, column):
    """Read a canonical Appendix C table by its first column, not an example ID."""
    header = re.search(r'^\|[ \t]*' + column + r'[ \t]*\|.*\n\|[-:| \t]+\n', text, re.M)
    if header:
        for line in text[header.end():].splitlines():
            if not line.startswith('|'):
                break
            cells = line.strip()[1:].removesuffix('|')
            yield [cell.strip('` \t') for cell in re.split(r'(?<!\\)\|', cells)]


def _missing_job_fields(text, contracts, markers):
    # Each ID starts a job and the next schema completes it.
    job = ''
    for label, value in _master_bullets(_master_section(text, '5.4')):
        if label not in ('Job envelope contract ID', 'Job envelope schema'):
            continue
        value = value.partition(' (example:')[0].strip('` \t')
        if re.fullmatch(markers, value):
            value = ''
        if label == 'Job envelope contract ID':
            if job:
                yield 'SCHEMA_REF'
            job = value
        else:
            if value and job not in contracts:
                yield 'JOB_ENVELOPE_ID'
            if job and not value:
                yield 'SCHEMA_REF'
            job = ''
    if job:
        yield 'SCHEMA_REF'


def _missing_record_fields(author, text):
    """Recover cleared or deleted Appendix C fields before applying master_pending."""
    for number in ('2.4', '4.4', '4.5', '5.4'):
        template = _master_section(author, number).replace('**', '')
        entries = list(_master_bullets(_master_section(text, number).replace('**', '')))
        # Each event and command has its own indented fields. A later record
        # must not supply the missing producer or handler of an earlier one.
        count = 1
        for indent, label, example in re.findall(r'^([ \t]*)- ([^:\n]+): (`\[\[.*)$', template, re.M):
            if label == 'Feature flags':
                continue
            values = [value for name, value in entries if name == label]
            keys = re.findall(r'\[\[([A-Z_]+)\]\]', example)
            if not indent:
                count = max(1, len(values))
            if len(values) < count:
                yield from keys
            for value in values:
                if len(keys) == 2:  # Name (schema ID)
                    name, _, schema = value.removesuffix(')').partition('(')
                    if not name.strip('` \t'):
                        yield keys[0]
                    if not schema.strip('` \t'):
                        yield keys[1]
                elif not value.removesuffix(example.partition(']]`')[2].strip()).strip('` \t'):
                    yield keys[0]


def document_check(kind, data, authors, *, project=None, master_profile=None, manifest=None, document_path=None, edition=EDITION):
    if edition not in SUPPORTED_EDITIONS: raise ValueError('unsupported scaffold edition')
    if manifest is not None and manifest.get('standardVersion') != edition: raise ValueError('document manifest edition differs')
    text = document_prose(data.decode('utf-8')); fields = metadata(text)
    required = manifest['requiredDocMetadata'][kind] if manifest is not None else ('Doc ID', 'Owner', 'Status', 'Governing standard')
    for key in required:
        if not fields.get(key, '').strip() or re.search(r'\{\{|\[\[|<[^>]+>', fields[key]):
            raise ValueError(f'{kind}: complete metadata required: {key}')
    if 'Last updated' in fields:
        try:
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', fields['Last updated']):raise ValueError('date format')
            datetime.strptime(fields['Last updated'], '%Y-%m-%d')
        except ValueError: raise ValueError(kind + ': Last updated must be YYYY-MM-DD')
    if fields['Status'] not in ('draft', 'active', 'frozen', 'deprecated'):
        raise ValueError(kind + ': invalid Status')
    if not re.search(r'\bv?' + re.escape(edition) + r'(?![\w+-]|\.\w)', fields['Governing standard']):
        raise ValueError(kind + ': Governing standard must name ' + edition)
    if kind == 'master_doc':
        if fields.get('Doc family role') != 'canonical_entrypoint': raise ValueError('Master must be canonical_entrypoint')
        project = fields.get('Project slug', '')
        if not re.fullmatch(r'[a-z][a-z0-9-]{1,62}[a-z0-9]', project): raise ValueError('invalid Project slug')
        if normalize_document_path(fields.get('Canonical doc path', '')) != 'docs/master_doc.md': raise ValueError('Master DOC_PATH must be docs/master_doc.md')
        if fields.get('Conformance profile') not in ('L0', 'L1', 'L2'): raise ValueError('invalid Conformance profile')
        if fields.get('Interaction profile') not in ('headless', 'standard_ui'):
            raise ValueError('supported Interaction profile: headless or standard_ui; HFVI is not supported')
        if fields['Interaction profile'] == 'headless':
            surfaces = _master_section(text, '3.1') or text
            for label, entry in _master_bullets(surfaces):
                if label.casefold() not in ('web', 'mobile web (h5)', 'admin console'):
                    continue
                value = _master_value(entry).casefold()
                # The template's required fields below handle missing declarations.
                if not value or re.fullmatch(r'\{\{[^{}]+\}\}|\[\[[^\[\]]+\]\]', value):
                    continue
                if value not in ('n', 'no', 'false', '0', 'none', 'n/a', 'not applicable', '否', '无', '不适用'):
                    raise ValueError('UI surfaces require a full UI Spec. Use N for an absent surface.')
    elif 'Parent Master Doc' in fields and normalize_document_path(fields['Parent Master Doc']) != 'docs/master_doc.md':
        raise ValueError(kind + ': Parent Master Doc must be docs/master_doc.md')
    if kind == 'headless_surface_note' and fields.get('Interaction profile') != 'headless':
        raise ValueError('Headless Surface Note must declare headless')
    if kind == 'ui_spec' and fields.get('Interaction profile', master_profile) != 'standard_ui':
        raise ValueError('UI Spec must declare standard_ui')
    if project is not None and fields.get('Project slug', project) != project:
        raise ValueError(kind + ': Project slug differs from Master')
    if 'Canonical doc path' in fields:
        declared=normalize_document_path(fields['Canonical doc path'])
        if declared not in DOCUMENT_PATHS[kind] or (document_path is not None and declared != document_path):
            raise ValueError(kind + ': Canonical doc path differs from output path')
    def title(value):
        value=re.sub(r'^#{1,6}\s+', '', value).strip().rstrip('#').strip()
        value=re.sub(r'\s+\([^()]*\)\s*$', '', value)
        return re.sub(r'^[0-9]+(?:\.[0-9]+)*\.?\s+', '', value).casefold()
    author = authors[kind]
    if kind in ('headless_surface_note', 'context_pack'):
        markers=set(re.findall(r'<([^<>\n]+)>', author))
        # Appendix M's standalone fields need visible values, not just headings.
        required_sections = {}
        section = None
        for line in document_prose(author).splitlines():
            if re.match(r'^#{1,6}\s+', line): section = line.lstrip('# ').strip()
            elif section is not None and re.fullmatch(r'\s*<[^<>\n]+>\s*', line):
                required_sections[section] = False
        section_keys = {title(name): name for name in required_sections}
        section = 'Document Control'
        active_section = None
        active_level = 0
        for line in text.splitlines():
            heading = re.match(r'^(#{1,6})\s+', line)
            if heading:
                section = line.lstrip('# ').strip()
                required_section = section_keys.get(title(line))
                if required_section is not None:
                    active_section, active_level = required_section, len(heading[1])
                elif len(heading[1]) <= active_level:
                    active_section = None
                continue
            value = re.sub(r'^\s*(?:[-+*]|\d+[.)])\s+(?:\[[ xX]\]\s+)?', '', line).strip().strip('`*_~').strip()
            # Literal prose is not another renderer pass; only an unresolved
            # whole value (including list/format wrappers above) is a missing field.
            marker = re.fullmatch(r'<([^<>\n]+)>', value)
            if marker and marker[1] in markers:
                raise ValueError(kind + ': Appendix M still contains unfilled required values in ' + section + ': ' + value)
            if active_section is not None and value:
                required_sections[active_section] = True
        for section, supplied in required_sections.items():
            if not supplied:
                raise ValueError(kind + ': Appendix M requires visible content in ' + section)
    actual = [(len(h)-len(h.lstrip('#')), title(h)) for h in headings(text)]
    required_sections = manifest['requiredSections'][kind] if manifest is not None else headings(author)[1:]
    for required in required_sections:
        if title(required) not in {h for _,h in actual}:
            raise ValueError(kind + ': missing required section: ' + required)
    for parent, children in (manifest or {}).get('requiredSubsections', {}).get(kind, {}).items():
        start=next((i for i,(_,h) in enumerate(actual) if h==title(parent)), None)
        if start is None:raise ValueError(kind + ': missing required section: ' + parent)
        level=actual[start][0];end=next((i for i in range(start+1,len(actual)) if actual[i][0]<=level),len(actual))
        for required in children:
            if title(required) not in {h for _,h in actual[start+1:end]}:
                raise ValueError(kind + ': missing required subsection: ' + parent + ' / ' + required)
    # Fenced examples and syntax descriptions do not become unfinished project fields.
    pending = set(re.findall(r'\{\{([^{}\n]+)\}\}', text)) - {'REQUIRED_PLACEHOLDER', 'OPTIONAL_PLACEHOLDER'}
    if edition == EDITION:
        # The heading immediately before Document Control can supply the title.
        titles = [fields.get('Doc Title', '')]
        if kind == 'master_doc':
            titles.append(fields.get('Project / Product name', ''))
        heading = re.search(r'^#{1,6}[ \t]+([^\s#].*)\n\s*#{1,6}[ \t]+(?:0\. )?Document Control\b',
                            text, re.M | re.I)
        if heading:
            titles.append(heading[1])
        if not any(t.strip() and not re.search(r'\{\{|\[\[|<[^>]+>', t) for t in titles):
            pending.add('Doc Title')
        if (kind == 'ui_spec' and '**Approved design baseline**' in author
                and not fields.get('Approved design baseline', '').strip()):
            pending.add('FIGMA_OR_PROTOTYPE_URL')
    if kind == 'master_doc':
        # Only the pinned author's fields participate. The selected records
        # are those with one or more of their original markers filled.
        markers = r'\{\{([^{}\n]+)\}\}|\[\[([^\[\]\n]+)\]\]'
        prose = document_prose(author)
        available = {a or b for a, b in re.findall(markers, prose)}
        unfilled = pending | set(re.findall(r'\[\[([^\[\]\n]+)\]\]', text))
        # An omitted optional row or a blank cell is not a supplied value.
        row_pattern = r'^\|[ \t]*`?(ID-[A-Z-]+|FX-00[12]|API-001)`?[ \t]*\|(.*)$'
        rows = dict(re.findall(row_pattern, text, re.M))

        def missing_cells(template, cells):
            for i, cell in enumerate(template):
                if i >= len(cells) or not cells[i].strip('` \t') or re.fullmatch(markers, cells[i].strip('` \t')):
                    yield from (a or b for a, b in re.findall(markers, cell))

        for name, row in re.findall(row_pattern, prose, re.M):
            if name == 'API-001' and 'CONTRACT_ID' in available:
                continue  # The current template uses project-defined API IDs.
            unfilled.update(missing_cells(row.split('|'), re.split(r'(?<!\\)\|', rows.get(name, ''))))

        if 'CONTRACT_ID' in available:
            inventory = list(_master_rows(text, 'Contract ID'))
            template = next(_master_rows(prose, 'Contract ID'))
            for cells in inventory or [[]]:
                pending.update(missing_cells(template, cells))

            # A CLI contract may have fixtures, but cannot serve as an API.
            # Project-specific API types and IDs are valid.
            contracts = {row[0] for row in inventory}
            pending.update(_missing_job_fields(text, contracts, markers))
            api_ids = {row[0] for row in inventory if len(row) > 1 and row[1].upper() != 'CLI'}
            api_template = next(_master_rows(prose, 'API ID'))
            apis = list(_master_rows(text, 'API ID'))
            for cells in apis or [[]]:
                missing = set(missing_cells(api_template, cells))
                unfilled.update(missing)
                if cells and API_FIELDS - missing and cells[0] not in api_ids:
                    pending.add('API ID')
            for cells in _master_rows(text, 'Fixture ID'):
                fields_needed = ('Fixture path', 'Fixture checks')
                filled = {key for key, value in zip(fields_needed, cells[3:5])
                          if value and not re.fullmatch(markers, value)}
                if not filled:
                    continue
                pending.update(set(fields_needed) - filled)
                if cells[1] not in contracts:
                    pending.add('Fixture contract')

            vendor = next(_master_rows(prose, 'Dependency/Vendor'))
            for cells in list(_master_rows(text, 'Dependency/Vendor')) or [[]]:
                unfilled.update(missing_cells(vendor, cells))

            unfilled.update(_missing_record_fields(prose, text))

        # Keep the template's field names when the author clears a value.
        deployment = dict(_master_bullets(_master_section(text, '4.4') or text))
        migration = dict(_master_bullets(_master_section(text, '9.3') or text))
        # Both sections say "Feature flags", but only §4.4 is optional at L0.
        for number, key in [('4.4', 'FLAGS_POLICY'), ('9.2', 'ID-FEATURE-FLAGS_REFERENCE')]:
            flag = dict(_master_bullets(_master_section(text, number))).get('Feature flags', '')
            if not _master_value(flag.partition('(if selected,')[0]):
                unfilled.add(key)
        for label, key in re.findall(r'^- ([^:\n]+): `(?:\{\{|\[\[)([A-Z_]+)', prose, re.M):
            if key in _DEPLOYMENT and not _master_value(deployment.get(label, '')):
                unfilled.add(key)
            if key in _MIGRATION and not _master_value(migration.get(label, '')):
                unfilled.add(key)

        def declaration(entries, label):
            match = re.match(r'([a-zA-Z]+)\b', _master_value(entries.get(label, '')))
            return match[1] if match else ''
        surfaces = dict(_master_bullets(_master_section(text, '3.1')))
        for label, placeholder in _master_bullets(_master_section(prose, '3.1')):
            field = re.fullmatch(r'\{\{([A-Z_]+)\}\}', _master_value(placeholder))
            value = _master_value(surfaces.get(label, ''))
            if field and (not value or re.fullmatch(markers, value)):
                if fields['Status'] != 'draft':
                    raise ValueError(f'{kind}: unfilled required surface: {label} ({field[1]})')
                pending.add(field[1])
        pending = master_pending(pending, available, unfilled, fields['Conformance profile'],
                                 declaration(surfaces, 'Public API'), declaration(migration, 'Breaking changes'))
    if fields['Status'] != 'draft' and pending: raise ValueError(kind + ': active/frozen document has unfilled required fields')
    return fields, sorted(pending)


def resource_manifest(cadence, snapshot=None):
    def content(name): return read(local(cadence, name)) if snapshot is None else snapshot[name][0]
    registry_data = content('cadence-registry/registry.json')
    registry = json.loads(registry_data)
    if not registry.get('registryId') or not isinstance(registry.get('entries'), list): raise ValueError('native registry required')
    resources = {'cadence-registry/registry.json': digest(registry_data)}
    for entry in registry['entries']:
        path = (cadence / 'cadence-registry' / entry['ref']).resolve()
        if not path.is_relative_to(cadence.resolve()): raise ValueError('registry target escapes Cadence')
        name = str(path.relative_to(cadence.resolve()))
        if digest(content(name)) != entry['digest']: raise ValueError('registry target digest differs: ' + entry['id'])
        resources[name] = entry['digest']
    return resources


def required_documents(fields, master_refs):
    """Canonical documents only. A headless UI link may lead to a navigation page."""
    required = {'headless_surface_note'} if fields['Interaction profile'] == 'headless' else {'ui_spec'}
    if fields['Conformance profile'] == 'L2': required.add('context_pack')
    for kind in ('headless_surface_note', 'context_pack'):
        if set(DOCUMENT_PATHS[kind]) & master_refs: required.add(kind)
    return required


def _headless_pointer(data):
    """§9.3 allows a pointer only alongside the independently checked note."""
    text = document_prose(data.decode()).strip()
    if not re.match(r'^(?:#{1,6} +)?`?UI_SPEC *= *N/A`? *$', text, re.M):
        return False
    # Both supported UI files live next to the note. Check the actual link
    # destination, not a filename in its label, a code example or a comment.
    if not re.search(r'^[^\n`]*?(?<![!\\])\[[^\]\n]+\]\((?:\./|\.\./docs/)?headless_surface_note\.md(?:#[^\s)]+)?\)',
                     text, re.M):
        raise ValueError('UI_SPEC = N/A must link to headless_surface_note.md')
    return True


def _publish(staged, destination, empty_inode=None):
    """Linux no-replace publish; an existing empty directory is exchanged atomically."""
    if sys.platform != 'linux': raise ValueError('1.5 scaffold publication currently supports Linux')
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, 'renameat2'):raise ValueError('atomic 1.5 publication requires Linux renameat2')
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    flag = 1
    if empty_inode is not None:
        st = destination.lstat()
        if (st.st_dev, st.st_ino) != empty_inode or destination.is_symlink() or any(destination.iterdir()):
            raise ValueError('destination changed during creation')
        flag = 2
    if rename(-100, os.fsencode(staged), -100, os.fsencode(destination), flag):
        raise OSError(ctypes.get_errno(), 'destination publication refused')
    if flag == 2:
        # The exchanged directory must be the exact empty destination checked above.
        st = staged.lstat()
        if (st.st_dev, st.st_ino) != empty_inode or any(staged.iterdir()):
            if rename(-100, os.fsencode(staged), -100, os.fsencode(destination), 2):
                raise PublicationRecoveryRequired('publication conflict; recover the preserved directory at '+str(staged.parent))
            raise ValueError('destination was occupied during publication')
        staged.rmdir()


def create(*, factory_root, dest_dir, master_doc_path, ui_spec_path=None,
           from_suite=None, headless_note_path=None, context_pack_path=None,
           extension_manifest_path=None, change_id=None, intent='', init_git=True,
           overwrite=False, change_empty=False, edition=EDITION):
    from .repo_factory import maybe_git_init, finalize_bootstrap_provenance, new_change, ensure_product_repo_permissions
    if edition not in SUPPORTED_EDITIONS: raise ValueError('unsupported scaffold edition')
    if not from_suite: raise ValueError('1.5 create requires --from-suite with a fixed synced workspace')
    if not init_git: raise ValueError('first 1.5 scaffold supports Git bootstrap only')
    if sys.platform != 'linux': raise ValueError('1.5 scaffold currently supports Linux')
    destination = Path(dest_dir).expanduser().absolute()
    if destination.is_symlink() or (destination.exists() and (not destination.is_dir() or any(destination.iterdir()))):
        raise ValueError('1.5 create requires a new or empty real directory; overwrite is unsupported')
    empty_inode = None
    if destination.exists():
        st = destination.stat();empty_inode = (st.st_dev, st.st_ino)
    suite, modules, report = suite_inputs(from_suite)
    resolved_destination = destination.resolve()
    for source in (suite, *modules.values(), Path(factory_root).resolve()):
        if source == resolved_destination or source.is_relative_to(resolved_destination) or resolved_destination.is_relative_to(source):
            raise ValueError('destination must be separate from source resources')
    pins = {row['id']: row['expectedPinValue'] for row in report['modules']}
    identity, templates, helper = code_identity(modules['dasops'], Path(factory_root), pins['dasops'])
    standard = modules['das-standard']; cadence = modules['cadence-oss']
    standard_data = source_snapshot(standard, ['VERSION', 'standard_manifest.json', 'template_catalog.json'], pins['das-standard'])
    if standard_data['VERSION'][0].decode().strip() != edition: raise ValueError('Suite does not select Standard ' + edition)
    manifest = json.loads(standard_data['standard_manifest.json'][0]);catalog = json.loads(standard_data['template_catalog.json'][0])
    if manifest.get('standardVersion') != edition or catalog.get('standardVersion') != edition: raise ValueError('Standard catalog/manifest edition mismatch')
    entries = {e['docType']: e for e in catalog['templates']}
    standard_files=set(SCHEMAS.values()) | {'standard_manifest.schema.json','template_catalog.schema.json'} | {e['artifactPath'] for e in entries.values()}
    standard_data.update(source_snapshot(standard, sorted(standard_files), pins['das-standard']))
    authors = {kind: author_section(e, standard_data[e['artifactPath']][0]) for kind,e in entries.items()}
    master = read(master_doc_path); fields, _ = document_check('master_doc', master, authors, manifest=manifest, edition=edition)
    master_refs=document_references(master.decode())
    profile = fields['Interaction profile']; documents = {'master_doc': ('docs/master_doc.md', master)}
    inputs = {'ui_spec': ui_spec_path, 'headless_surface_note': headless_note_path, 'context_pack': context_pack_path}
    required = required_documents(fields, master_refs)
    pointer = None
    for kind, source in inputs.items():
        if source is None and (kind in required or set(DOCUMENT_PATHS[kind]) & master_refs):
            raise ValueError('required document: ' + kind)
        if source is not None:
            data = read(source)
            path = select_document_path(kind, master_refs, metadata(data.decode()))
            if kind == 'ui_spec' and profile == 'headless' and _headless_pointer(data):
                pointer = (path, data)
                continue
            document_check(kind, data, authors, project=fields['Project slug'], master_profile=profile, manifest=manifest, document_path=path, edition=edition)
            documents[kind] = (path, data)
    extension = read(extension_manifest_path) if extension_manifest_path else None
    if extension is None and 'local_extension_manifest.json' in master_refs:
        raise ValueError('Master references a missing extension manifest')
    if extension is not None:
        check_extension_manifest(extension, standard / 'local_extension_manifest.schema.json',
                                 json.loads(standard_data['local_extension_manifest.schema.json'][0]), edition=edition)
        if 'local_extension_manifest.json' not in master_refs: raise ValueError('Master must reference supplied extension manifest')
    suite_commit = git(suite, 'rev-parse', 'HEAD')
    suite_data = source_snapshot(suite, [*SUITE_FILES, 'schemas'], suite_commit)
    upstream = {name: suite_data[name][0] for name in SUITE_FILES}
    closure = json.loads(upstream['suite_version_closure.json']);tooling = json.loads(upstream['suite.tooling_lock.json'])
    if closure['standardVersion'] != edition or closure['standardManifestVersion'] != edition: raise ValueError('Suite closure edition differs')
    for key, name in [('standard','das-standard'), ('factory','dasops'), ('verifyRuntime','cadence-oss')]:
        if closure['refs'][key]['pinValue'] != pins[name]: raise ValueError('Suite selection changed during creation')
    native_data = source_snapshot(cadence, ['cadence-registry/registry.json', 'cadence-core/internal/config/config.schema.json'], pins['cadence-oss'])
    registry = json.loads(native_data['cadence-registry/registry.json'][0])
    targets = []
    for entry in registry['entries']:
        target = (cadence / 'cadence-registry' / entry['ref']).resolve()
        if not target.is_relative_to(cadence.resolve()): raise ValueError('registry target escapes Cadence')
        targets.append(str(target.relative_to(cadence.resolve())))
    native_data.update(source_snapshot(cadence, targets, pins['cadence-oss']))
    resources = resource_manifest(cadence, native_data)
    prefix = 'tooling/das/suite/'
    derived = json.loads(json.dumps(closure));derived['$schema'] = 'standard/suite_version_closure.schema.json'
    derived['suiteLockRef'] = file_ref(prefix+'suite_lock.json')
    derived['lockRefs'] = dict(suiteToolingLock=file_ref(prefix+'suite.tooling_lock.json'), repoToolingLock=file_ref('tooling_lock.json'))
    lock = dict(schemaVersion='1.0.0', standardManifestVersion=edition,
                sourceOfTruth=dict(kind='git', uri='.', pinType='commit', pinValue='0'*40, floating=False),
                verifyRuntime=closure['refs']['verifyRuntime'], suiteVersionClosureRef=file_ref('tooling/das/suite_version_closure.json'),
                suiteLockRef=derived['suiteLockRef'], verifyRegistryRef=file_ref(VENDOR+'/cadence-registry/registry.json'),
                toolchain=observe_toolchain())
    lock['mirrors']=[dict(kind='standard_local_copy',path='tooling/das/standard',
                          sourceOfTruth=closure['refs']['standard']['uri'],
                          mirrorPurpose='Selected pinned templates and schemas for offline scaffold checks',
                          localModificationsAllowed=False,snapshotRef=closure['refs']['standard'])]
    policies = [e['id'] for e in registry['entries'] if e['kind']=='policyPack' and e['id']=='scaffold-v15']
    if not policies: raise ValueError('selected Cadence does not include scaffold-v15 metadata for its existing core checks')
    native = dict(projectId=fields['Project slug'], mode='strict_offline', closureRef='tooling/das/suite_version_closure.json',
                  toolingLock='tooling_lock.json', runtimeRef=VENDOR+'/cadence-sandbox/runtime_profile.json',
                  registryRef=VENDOR+'/cadence-registry/registry.json', sandboxRef=VENDOR+'/cadence-sandbox/sandbox_profile.json',
                  policies=policies, ui=dict(enabled=False))
    selected = dict(suiteCommit=suite_commit, factoryCodeDigest=identity,
                    runtime=closure['refs']['verifyRuntime'], suiteFiles={k:digest(v) for k,v in upstream.items()})
    destination.parent.mkdir(parents=True, exist_ok=True)
    directory=tempfile.mkdtemp(prefix='.dasops-create-', dir=destination.parent)
    preserve=False
    try:
        staged = Path(directory) / 'repo';staged.mkdir();write_snapshot(staged, templates)
        # Adapt only factory-owned guidance, before importing user documents.
        document_paths = [path for path, _ in documents.values()]
        for name in ('AGENTS.override.md', 'docs/guides/dont_blame_ai.md',
                     'docs/policies/AGENT_OPERATING_MODEL.md', 'openspec/project.md',
                     'openspec/specs/README.md'):
            guidance = staged/name
            guidance.write_text(re.sub(
                r'(?m)^( *)- (`?)docs/master_doc\.md\2[^\n]*\n\1- \2docs/ui_spec\.md\2[^\n]*',
                lambda match: '\n'.join(match[1]+'- '+match[2]+path+match[2] for path in document_paths),
                guidance.read_text()))
        plan = staged/'openspec/schemas/das-standard/templates/verification_plan.md'
        plan.write_text(verification_plan(plan.read_text(), document_paths, has_ui='ui_spec' in documents, edition=edition))
        if profile == 'headless' and 'ui_spec' not in documents:
            for guidance in staged.rglob('*.md'):
                guidance.write_text(guidance.read_text().replace('docs/ui_spec.md','docs/headless_surface_note.md'))
        delta=staged/'openspec/schemas/das-standard/templates/master_doc_delta.md'
        delta_text = delta.read_text().replace('./scripts/verify --mode backend', _plan_command('your-change'))
        if edition == '1.5.0-beta.2':
            delta_text += ('\nFor changed claims, link the owning Module Doc or Master record '
                           'and the selected verification plan (Standard guide '
                           '`guides/domain-behavior-and-reuse.md` §§17–22).\n')
        delta.write_text(delta_text)
        _adapt_verify_guidance(staged)
        (staged / 'docs/ui_spec.md').unlink(missing_ok=True)
        (staged / 'local_extension_manifest.json').unlink(missing_ok=True)
        # Adapt remaining factory-owned path mentions before importing user bytes.
        for guidance in [*staged.rglob('*.md'), *staged.rglob('*.yaml')]:
            text=guidance.read_text()
            for kind,(path,_) in documents.items():text=text.replace(DOCUMENT_PATHS[kind][0],path)
            guidance.write_text(text)
        for path,data in documents.values(): (staged / path).write_bytes(data)
        if pointer: (staged / pointer[0]).write_bytes(pointer[1])
        if extension is not None: (staged/'local_extension_manifest.json').write_bytes(extension)
        for name,data in upstream.items():
            target = staged/prefix/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data)
        write_snapshot(staged/prefix, {name:value for name,value in suite_data.items() if name.startswith('schemas/')})
        standard_dir=staged/'tooling/das/standard';standard_dir.mkdir(parents=True)
        write_snapshot(standard_dir, standard_data)
        standard_digests={name:digest(value[0]) for name,value in standard_data.items()}
        write_json(staged/'tooling/das/suite_version_closure.json', derived)
        write_json(staged/'tooling_lock.json', lock)
        (staged/'cadence.yaml').write_text(yaml.safe_dump(native,sort_keys=False))
        native_schema=native_data['cadence-core/internal/config/config.schema.json'][0]
        (staged/'tooling/das/native-config.schema.json').write_bytes(native_schema)
        (staged/'VERIFY_REQUIREMENTS.md').write_text('# Product verification scope\n\n`./scripts/verify --scope scaffold` checks generated structure, documents and fixed sources.\nFull verification requires `--verification-plan openspec/changes/your-change/verification_plan.md`, completed documents and an installed fixed runtime.\nThe selected plan must have one non-empty das-product-checks block listing executable scripts and required JUnit classname::name cases. Each script writes its native report to DAS_TEST_REPORT; exit 0 alone cannot pass.\nUI/mixed products must include frontend with command scripts/verify-frontend. Headless business/database/game checks use the same selected-test interface.\nReports and failed-command logs remain in ignored .cadence/out/product-checks directories. The current core scanner does not execute UI tests or certify complete DAS conformance.\n')
        (staged/'README.md').write_text('# DAS '+edition+' product scaffold\n\nCanonical documents:\n'+''.join('- '+path+'\n' for path,_ in documents.values())+'\nRun `./scripts/verify --scope scaffold` before runtime installation.\nInstall from the selected fixed Suite with `./scripts/install_cadence_vendor.sh --from-suite /path/to/suite`.\nThen run `./cadencew doctor` and `./cadencew verify --profile dev`.\nSelect actual product tests in the OpenSpec change verification plan and run `./scripts/verify --verification-plan openspec/changes/your-change/verification_plan.md`.\nFull verification fails for an absent/empty plan, unfinished inputs or missing/failing required JUnit cases; exit 0 alone is insufficient.\nCreation does not grant approval or certify full DAS conformance.\n')
        manual=staged/'docs/USER_MANUAL.md'
        manual.write_text(product_manual(manual.read_text(),
                          [path for path,_ in documents.values()],
                          (staged/'local_extension_manifest.json').is_file(), edition=edition))
        (staged/'vendor/README.md').write_text('''# Vendor folder

Run this from the product root to install the selected Cadence source and resources:

```bash
./scripts/install_cadence_vendor.sh --from-suite /path/to/validated-suite-workspace
```

This 1.5 installer reads the fixed Suite workspace; it does not clone a tip or
copy a sibling release directory. Use --force explicitly to replace an existing
installation. See [the product manual](../docs/USER_MANUAL.md) for prerequisites,
identity checks, failure recovery and the finite verification scope.
The canonical Standard entry remains STANDARD_REF.md.
''')
        ci = staged/'.github/workflows/ci.yml'
        selected_plan = 'openspec/changes/'+(change_id or 'your-change')+'/verification_plan.md'
        ci.write_text(ci.read_text().replace('          persist-credentials: false\n',
                      '          persist-credentials: false\n          fetch-depth: 0\n', 1).replace(
                      '          ./scripts/verify\n',
                      '          ./scripts/verify --verification-plan '+shlex.quote(selected_plan)+'\n', 1))
        (staged/'STANDARD_REF.md').write_text('# Governing Standard\n\nDAS '+edition+'\n\n'+json.dumps(closure['refs']['standard'],sort_keys=True)+'\n')
        state=dict(standardRelease=edition, projectId=fields['Project slug'], interactionProfile=profile,
                   documents={kind:path for kind,(path,_) in documents.items()}, selectedSources=selected,
                   standardFileDigests=standard_digests,
                   nativeSchemaDigest=digest(native_schema),
                   resourceDigests=resources, documentAuthors={kind:digest(author.encode()) for kind,author in authors.items()})
        write_json(staged/STATE,state)
        (staged/'scripts/das_scaffold.py').write_bytes(helper)
        for name,command in [('verify','verify'),('install_cadence_vendor.sh','install')]:
            (staged/'scripts'/name).write_text('#!/usr/bin/env bash\nset -euo pipefail\nROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"\nexec "${PYTHON:-python3}" -B "$ROOT/scripts/das_scaffold.py" '+command+' --repo-root "$ROOT" "$@"\n')
        (staged/'scripts/verify-frontend').write_text('#!/usr/bin/env bash\nset -euo pipefail\necho "Implement the product UI tests in scripts/verify-frontend and write native JUnit XML to DAS_TEST_REPORT; core checks and evidence-file presence do not execute UI tests." >&2\nexit 1\n')
        (staged/'cadencew').write_text('#!/usr/bin/env bash\nset -euo pipefail\nROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nexec "${PYTHON:-python3}" -B "$ROOT/scripts/das_scaffold.py" run --repo-root "$ROOT" -- "$@"\n')
        doc_lines='\n'.join('    - '+path for path,_ in documents.values())
        for p in [staged/'openspec/config.yaml', staged/'openspec/schemas/das-standard/schema.yaml',
                  *(staged/'openspec/schemas/das-standard/templates').glob('*.md')]:
            text=p.read_text();text=text.replace('    - docs/master_doc.md\n    - '+documents.get('ui_spec',('docs/ui_spec.md',))[0],doc_lines)
            text=text.replace('        - docs/master_doc.md\n        - '+documents.get('ui_spec',('docs/ui_spec.md',))[0],doc_lines.replace('    -','        -'))
            text=text.replace('docs/ui_spec.md','docs/headless_surface_note.md') if profile=='headless' and 'ui_spec' not in documents else text
            p.write_text(text)
        (staged/'.dasops_product_repo').write_text('DAS 1.5 product scaffold\n')
        with (staged/'.gitignore').open('a') as stream: stream.write('\n# Local runtime builds and execution evidence\n.cadence/bin/\n.cadence/out/\n.cadence/tmp/\nvendor/cadence/\n')
        ensure_product_repo_permissions(staged)
        if change_id: new_change(staged,change_id,intent,empty=change_empty)
        maybe_git_init(staged);finalize_bootstrap_provenance(staged)
        result=verify(staged,scope='scaffold')
        if not result['ok']: raise ValueError('; '.join(result['problems']))
        try: _publish(staged,destination,empty_inode)
        except PublicationRecoveryRequired:
            preserve=True
            raise
    finally:
        if not preserve: shutil.rmtree(directory)
    return destination


def check_entry_files(root, documents):
    required = [*ENTRY_FILES, *('openspec/schemas/das-standard/templates/'+name for name in CHANGE_TEMPLATES)]
    executable = ['scripts/verify', 'scripts/install_cadence_vendor.sh', 'cadencew']
    if 'ui_spec' in documents:
        required.append('scripts/verify-frontend');executable.append('scripts/verify-frontend')
    for name in required:
        try: read(local(root, name))
        except (OSError,ValueError) as exc: raise ValueError('required scaffold file missing or unreadable: '+name) from exc
    for name in executable:
        if not os.access(local(root, name), os.X_OK): raise ValueError('scaffold entry is not executable: '+name)
    config=yaml.safe_load(read(root/'openspec/config.yaml'))
    schema=yaml.safe_load(read(root/'openspec/schemas/das-standard/schema.yaml'))
    if not isinstance(config,dict) or config.get('schema')!='das-standard' or not isinstance(config.get('context'),str):
        raise ValueError('invalid OpenSpec config')
    if not isinstance(schema,dict) or schema.get('name')!='das-standard' or schema.get('version')!=1:
        raise ValueError('invalid OpenSpec schema')
    artifacts=schema.get('artifacts',[])
    if (not isinstance(artifacts,list) or not all(isinstance(item,dict) for item in artifacts)
            or len(artifacts)!=len(CHANGE_TEMPLATES) or {item.get('template') for item in artifacts}!=set(CHANGE_TEMPLATES)):
        raise ValueError('OpenSpec change templates differ')
    instruction=next((item.get('instruction','') for item in artifacts if item.get('id')=='master-doc-delta'),'')
    for text in (config['context'],instruction):
        if not isinstance(text,str) or set(re.findall(r'^\s*-\s+(docs/\S+)\s*$',text,re.M))!=set(documents.values()):
            raise ValueError('OpenSpec document context differs from actual documents')


def verify(root, scope='scaffold', verification_plan=None):
    root=Path(root).resolve();problems=[];pending=[];checks=[]
    toolchain=dict(expected=[],observed=[],problems=[])
    try:
        state=load(root/STATE)
        edition=state['standardRelease']
        if edition not in SUPPORTED_EDITIONS: raise ValueError('unsupported scaffold edition')
        check_entry_files(root, state['documents'])
        base=root/'tooling/das/standard'
        for name,expected in state['standardFileDigests'].items():
            if digest(read(local(base,name)))!=expected:raise ValueError('Standard mirror changed: '+name)
        catalog=load(base/'template_catalog.json')
        if read(base/'VERSION').decode().strip()!=edition or catalog.get('standardVersion')!=edition:
            raise ValueError('Standard mirror edition differs from scaffold')
        authors={e['docType']:author_section(e,read(local(base,e['artifactPath']))) for e in catalog['templates']}
        for kind,author in authors.items():
            if digest(author.encode())!=state['documentAuthors'][kind]:raise ValueError('template author changed: '+kind)
        manifest=load(base/'standard_manifest.json')
        docs=state['documents'];master=read(local(root,docs['master_doc']));fields,_=document_check('master_doc',master,authors,manifest=manifest,edition=edition)
        master_refs=document_references(master.decode())
        required=required_documents(fields, master_refs)
        if not required<=set(docs):raise ValueError('missing conditional documents')
        if 'ui_spec' not in docs and set(DOCUMENT_PATHS['ui_spec']) & master_refs:
            pointer = local(root, select_document_path('ui_spec', master_refs))
            if not pointer.is_file():
                raise ValueError('missing conditional documents: ' + pointer.name)
            if not _headless_pointer(read(pointer)):
                raise ValueError('referenced UI Spec is not a headless navigation page')
        if fields['Interaction profile']!=state['interactionProfile'] or fields['Project slug']!=state['projectId']:
            raise ValueError('document identity differs from scaffold configuration')
        identifiers=set()
        for kind,path in docs.items():
            if kind!='master_doc' and path not in master_refs:raise ValueError('Master does not reference '+path)
            doc_fields,items=document_check(kind,read(local(root,path)),authors,project=state['projectId'],master_profile=state['interactionProfile'],manifest=manifest,document_path=path,edition=edition)
            if doc_fields['Doc ID'] in identifiers:raise ValueError('duplicate document identity')
            identifiers.add(doc_fields['Doc ID'])
            pending.extend(kind+': '+item for item in items)
        if (root/'local_extension_manifest.json').exists():
            check_extension_manifest(read(root/'local_extension_manifest.json'),base/'local_extension_manifest.schema.json',edition=edition)
            if 'local_extension_manifest.json' not in master_refs:raise ValueError('extension manifest is not referenced')
        elif 'local_extension_manifest.json' in master_refs:raise ValueError('referenced extension manifest missing')
        upstream=root/'tooling/das/suite'
        for name in SUITE_FILES:
            if digest(read(upstream/name))!=state['selectedSources']['suiteFiles'][name]:raise ValueError('Suite original changed: '+name)
            schema_check(load(upstream/name),upstream/'schemas/das-standard'/SCHEMAS[name])
        original=load(upstream/'suite_version_closure.json');derived=load(root/'tooling/das/suite_version_closure.json');lock=load(root/'tooling_lock.json')
        schema_check(derived,base/'suite_version_closure.schema.json');schema_check(lock,base/'tooling_lock.schema.json')
        if any(value.get(key)!=edition for value in (original,derived) for key in ('standardVersion','standardManifestVersion')):
            raise ValueError('Suite closure edition differs from scaffold')
        check_runtime_selection(root,state)
        toolchain=check_toolchain(lock['toolchain'])
        pending.extend(toolchain['problems'])
        for name in ('refs','standardVersion','standardManifestVersion','suiteVersion','factoryVersion','verifyRuntimeVersion'):
            if derived[name]!=original[name]:raise ValueError('derived closure identity changed: '+name)
        expected={'suiteToolingLock':'tooling/das/suite/suite.tooling_lock.json','repoToolingLock':'tooling_lock.json'}
        if derived['lockRefs']!={key:file_ref(value) for key,value in expected.items()}:raise ValueError('invalid product lock alignment')
        if derived['suiteLockRef']!=file_ref('tooling/das/suite/suite_lock.json') or lock['suiteLockRef']!=derived['suiteLockRef'] or lock['suiteVersionClosureRef']!=file_ref('tooling/das/suite_version_closure.json'):
            raise ValueError('product closure paths differ')
        for value in [derived['suiteLockRef'],*derived['lockRefs'].values(),lock['suiteVersionClosureRef']]:read(local(root,value))
        mirrors=lock.get('mirrors',[])
        if len(mirrors)!=1 or mirrors[0].get('snapshotRef')!=original['refs']['standard'] or mirrors[0].get('localModificationsAllowed') is not False or mirrors[0].get('path')!='tooling/das/standard':raise ValueError('Standard mirror source declaration differs')
        if lock['standardManifestVersion']!=derived['standardManifestVersion']:raise ValueError('product lock edition differs')
        if lock['verifyRuntime']!=derived['refs']['verifyRuntime']:raise ValueError('runtime identity differs')
        source=lock['sourceOfTruth']
        if source.get('uri')!='.' or source.get('kind')!='git' or source.get('pinType')!='commit':raise ValueError('unsupported product provenance')
        git(root,'merge-base','--is-ancestor',source['pinValue'],'HEAD')
        if digest(read(root/'tooling/das/native-config.schema.json'))!=state['nativeSchemaDigest']:raise ValueError('native schema identity differs')
        cfg=yaml.safe_load(read(root/'cadence.yaml'))
        schema_check(cfg,root/'tooling/das/native-config.schema.json')
        expected_config=dict(projectId=state['projectId'],mode='strict_offline',closureRef='tooling/das/suite_version_closure.json',toolingLock='tooling_lock.json',runtimeRef=VENDOR+'/cadence-sandbox/runtime_profile.json',registryRef=VENDOR+'/cadence-registry/registry.json',sandboxRef=VENDOR+'/cadence-sandbox/sandbox_profile.json',policies=['scaffold-v15'],ui=dict(enabled=False))
        if cfg!=expected_config:raise ValueError('native configuration differs from the supported scaffold profile')
        if lock['verifyRegistryRef']!=file_ref(cfg['registryRef']):raise ValueError('registry reference differs')
        runtime_installed=(root/VENDOR/'.dasops-install.json').is_file()
        if runtime_installed: installed(root)
        else: pending.append('runtime: not installed')
        if scope=='full':
            if pending:raise ValueError('full verification requires completed documents, matching toolchain and installed runtime')
            product_result=run_product_checks(root,verification_plan,has_ui='ui_spec' in docs)
            checks.extend(product_result['checks'])
            if not product_result['ok']:
                raise ValueError('; '.join(item['problem'] for item in checks if item.get('problem')))
            with runtime_guard(root) as guard:
                result=subprocess.run([str(_installed(root)),'verify','--profile','dev'],cwd=root,capture_output=True,text=True,check=False,pass_fds=(guard,))
            if result.returncode:
                detail='\n'.join(part.strip() for part in (result.stdout,result.stderr) if part.strip())
                raise ValueError(f'native core verification failed (exit {result.returncode}): '+detail)
            checks.append(dict(name='native-core',status='passed',policyMetadataOnly=True))
    except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError,yaml.YAMLError) as exc:problems.append(str(exc))
    return dict(ok=not problems,scope=scope,problems=problems,pendingItems=pending,checks=checks,toolchain=toolchain,
                qualification=False,coverage='scaffold structure'+(', selected product tests and existing native core checks' if scope=='full' else ''))


def bounded_input(path, limit):
    """Read finite, regular local input without interpreting links or remote refs."""
    path=Path(path)
    if path.is_symlink() or not path.is_file():raise ValueError('regular input file required: '+path.name)
    with path.open('rb') as stream:data=stream.read(limit+1)
    if len(data)>limit:raise ValueError(f'{path.name} exceeds input size limit ({limit} bytes)')
    return data


def _feature_scenarios(text):
    """Read the finite Appendix J comment convention, scoped to one scenario."""
    fields = {}
    fence = None
    for raw in text.splitlines():
        line = raw.strip()
        if fence:
            if line == fence:
                fence = None
            continue
        if line.startswith(('"""', '```')):
            fence = line[:3]
            continue
        item = re.fullmatch(r'#\s*(?:-\s*)?(Workflows|Requirements|Contracts|Gate):\s*(.*)', line)
        if item:
            values = [v.strip() for v in item[2].split(',')]
            if item[1] in fields or not all(values):
                fields[item[1]] = []
            else:
                fields[item[1]] = values
        elif line.startswith(('Scenario:', 'Scenario Outline:', 'Scenario Template:', 'Example:')):
            title = line.partition(':')[2].strip().split()
            if title:
                yield title[0], fields
            fields = {}
        elif line and not line.startswith(('#', '@')):
            fields = {}


def scenario_relations(root):
    """Resolve declared Appendix C links against current master and feature bytes."""
    master = local(root, 'docs/master_doc.md')
    if not master.exists():
        return []
    raw = bounded_input(master, PRODUCT_REPORT_LIMIT)
    master_pin = digest(raw)
    workflows, requirements, links, duplicates = set(), set(), [], set()
    owner, indent = None, 0
    for line in document_prose(raw.decode('utf-8')).splitlines():
        workflow = re.match(r'^#{1,6}\s+Workflow\s+(W\d+)\b', line)
        if workflow:
            name = line[workflow.end():].strip(' \t—–-:`')
            if not name or re.fullmatch(r'\[\[[A-Z0-9_]+\]\]|\{\{[A-Z0-9_]+\}\}', name):
                workflow = None
        bullet = re.match(_MASTER_BULLET, line)
        sibling = bullet and len(line) - len(line.lstrip()) <= indent
        if line.lstrip().startswith('#') or sibling:
            owner = None
        item = line[bullet.end():] if bullet else ''
        requirement = re.match(r'(\*\*|__|)(FR-\d+)\1\s*:', item)
        if requirement:
            title = _master_value(item[requirement.end():])
            if not title or re.fullmatch(r'\[\[[^\[\]]+\]\]|\{\{[^{}]+\}\}', title):
                owner = None
                continue
        if workflow or requirement:
            key = workflow[1] if workflow else requirement[2]
            ids = workflows if workflow else requirements
            if key in ids:
                duplicates.add(key)
            ids.add(key)
            if requirement:
                owner = key
                indent = len(line) - len(line.lstrip())
        declaration = re.match(r'^\*\*BDD scenarios?\*\*(?: \(recommended\))?\s*:\s*(.*)', item)
        if not declaration or '.feature' not in declaration[1]:
            continue
        link = re.fullmatch(r'`(SCN-\d+|W\d+\.S\d+)`\s*(?:→|->)\s*`([^`]+)`(?: \(see Appendix J\))?', declaration[1].strip())
        if not link or not owner:
            raise ValueError('invalid BDD scenario declaration or missing parent FR: ' + line.strip())
        links.append((owner, link[1], link[2]))
    if links and duplicates:
        raise ValueError('ambiguous Master declaration: ' + ', '.join(sorted(duplicates)))
    features, relations = {}, {}
    for owner, scenario, target in links:
        path, marker, fragment = target.partition('#')
        if marker and fragment != scenario:
            raise ValueError('scenario fragment differs from ' + scenario + ': ' + target)
        if not path.endswith('.feature'):
            raise ValueError('expected a local .feature reference: ' + target)
        if path not in features:
            data = bounded_input(local(root, path), PRODUCT_PLAN_LIMIT)
            features[path] = digest(data), list(_feature_scenarios(data.decode('utf-8')))
        pin, entries = features[path]
        selected = [fields for key, fields in entries if key == scenario]
        if len(selected) != 1:
            raise ValueError('scenario missing or ambiguous: ' + scenario + ' in ' + path)
        fields = selected[0]
        for field in ('Workflows', 'Requirements', 'Contracts', 'Gate'):
            if not fields.get(field):
                raise ValueError(scenario + ': missing ' + field)
        if not set(fields['Workflows']) <= workflows or not set(fields['Requirements']) <= requirements:
            raise ValueError(scenario + ': unresolved workflow or requirement in Master')
        if owner not in fields['Requirements'] or (scenario.startswith('W') and scenario.split('.')[0] not in fields['Workflows']):
            raise ValueError(scenario + ': inconsistent workflow or parent requirement')
        relation = dict(scenario=scenario, path=path, workflows=fields['Workflows'],
                        requirements=fields['Requirements'], contracts=fields['Contracts'],
                        gates=fields['Gate'], featureDigest=pin, masterDigest=master_pin)
        if relations.setdefault(scenario, relation) != relation:
            raise ValueError('conflicting scenario targets: ' + scenario)
    return list(relations.values())


def selected_scenario_cases(text):
    """Read explicit prose rows outside examples, leaving v1 JSON unchanged."""
    selected = []
    for line in document_prose(text).splitlines():
        # A top-level Markdown list marker can have at most three leading spaces.
        prefix = re.match(r'^ {0,3}[-+*]\s+BDD case\b', line)
        if not prefix:
            continue
        match = re.fullmatch(r':\s*`([^`]+)`\s*(?:→|->)\s*`([^`]+)`\s*', line[prefix.end():])
        if not match:
            raise ValueError('malformed BDD case selection')
        selected.append(match.groups())
    if len(set(selected)) != len(selected):
        raise ValueError('duplicate BDD case selection')
    return selected


def scenario_selection(root, text, checks):
    selected = selected_scenario_cases(text)
    if not selected:
        return []
    relations = {entry['scenario']: entry for entry in scenario_relations(root)}
    required = {case: check['id'] for check in checks for case in check['requiredTests']}
    bindings = []
    for scenario, case in selected:
        if scenario not in relations:
            raise ValueError('unresolved BDD scenario: ' + scenario)
        relation = relations[scenario]
        gates = {re.sub(r'\s+\([^()]*\)$', '', gate) for gate in relation['gates']}
        if case not in required or required[case] not in gates:
            raise ValueError(f'{scenario}: required testcase or gate mismatch: {case}')
        bindings.append(dict(**relation, case=case, check=required[case]))
    return bindings


def _scenario_results(bindings, record):
    observed = {}
    for case in record.get('testcases', []):
        key, status = case['id'], case['status']
        if key in observed:
            # Duplicate reports are invalid. Preserve an assertion failure in either order.
            status = 'failed' if 'failed' in (observed[key], status) else 'error'
        observed[key] = status
    return [dict(**item, execution=observed.get(item['case'], 'not_run'), acceptance='not_evaluated')
            for item in bindings if item['check'] == record['id']]


def load_product_check_plan(root, verification_plan, *, has_ui=False):
    if not verification_plan:
        raise ValueError('full product verification requires --verification-plan openspec/changes/<change-id>/verification_plan.md')
    path=local(root,verification_plan)
    relative=path.relative_to(root)
    if relative.parts[:2]!=('openspec','changes') or len(relative.parts)<4 or relative.name!='verification_plan.md':
        raise ValueError('select an OpenSpec change verification_plan.md inside openspec/changes')
    raw=bounded_input(path,PRODUCT_PLAN_LIMIT)
    text=raw.decode('utf-8')
    blocks=[]
    document_prose(text, product_blocks=blocks)
    if len(blocks)!=1:raise ValueError('verification plan requires exactly one complete das-product-checks JSON block')
    plan=json.loads(blocks[0],object_pairs_hook=_pairs)
    if not isinstance(plan,dict) or set(plan)!={'schemaVersion','checks'} or type(plan['schemaVersion']) is not int or plan['schemaVersion']!=1:
        raise ValueError('das-product-checks requires schemaVersion 1 and checks only')
    checks=plan['checks']
    if not isinstance(checks,list) or not 1<=len(checks)<=PRODUCT_CHECK_LIMIT:
        raise ValueError('das-product-checks requires a non-empty finite checks list')
    ids=set();commands=set();required=set()
    for check in checks:
        if not isinstance(check,dict) or set(check)!={'id','area','command','requiredTests'}:
            raise ValueError('product check requires id, area, command and requiredTests only')
        for field in ('id','area'):
            if not isinstance(check[field],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}',check[field]):
                raise ValueError('product check '+field+' must be a non-empty identifier')
        command=local(root,check['command'])
        check['command']=command.relative_to(root).as_posix()
        read(command)
        if not os.access(command,os.X_OK):raise ValueError('product check command is not executable: '+check['command'])
        if check['id'] in ids or check['command'] in commands:raise ValueError('duplicate product check id or command')
        ids.add(check['id']);commands.add(check['command'])
        cases=check['requiredTests']
        if not isinstance(cases,list) or not 1<=len(cases)<=PRODUCT_CASE_LIMIT:
            raise ValueError('product check requires non-empty requiredTests')
        for case in cases:
            if not isinstance(case,str) or len(case)>2048 or '::' not in case or not all(part.strip() for part in case.split('::',1)):
                raise ValueError('requiredTests entries must be classname::name identifiers')
            if case in required:raise ValueError('duplicate required testcase: '+case)
            required.add(case)
        if (check['area']=='frontend')!=(check['command']=='scripts/verify-frontend'):
            raise ValueError('frontend checks must execute scripts/verify-frontend')
    if has_ui and not any(check['area']=='frontend' for check in checks):
        raise ValueError('UI and mixed products require a selected frontend check executing scripts/verify-frontend')
    return dict(path=relative.as_posix(), digest=digest(raw), checks=checks,
                scenarios=scenario_selection(root, text, checks))


def read_product_test_report(path, required_tests):
    """Read actual JUnit testcase nodes; aggregate counts cannot establish a pass."""
    raw=bounded_input(path,PRODUCT_REPORT_LIMIT)
    text=raw.decode('utf-8-sig')
    if '\x00' in text or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',text,re.I) or re.search(r'<\?(?!xml(?:\s|\?>))',text,re.I):
        raise ValueError('JUnit DTD, entity declarations and processing instructions are forbidden')
    document=ET.fromstring(text)
    tag=lambda element:element.tag.rsplit('}',1)[-1]
    if tag(document) not in ('testsuites','testsuite'):raise ValueError('JUnit root must be testsuites or testsuite')
    parents={child:parent for parent in document.iter() for child in parent}
    nodes=[]
    for element in document.iter():
        if element.tag.startswith('{http://www.w3.org/2001/XInclude}') or any(
                key.rsplit('}',1)[-1] in {'href','src','schemaLocation','noNamespaceSchemaLocation','systemId'} for key in element.attrib):
            raise ValueError('JUnit external references are forbidden')
        if tag(element)=='testcase':
            parent=parents.get(element)
            if parent is None or tag(parent)!='testsuite':raise ValueError('JUnit testcase is outside a testsuite')
            while parent is not None:
                if tag(parent) not in {'testsuite','testsuites'}:raise ValueError('JUnit testcase is nested inside metadata')
                parent=parents.get(parent)
            nodes.append(element)
    if not nodes:raise ValueError('JUnit report contains zero testcase nodes')
    if len(nodes)>PRODUCT_CASE_LIMIT:raise ValueError('JUnit report exceeds testcase limit')
    cases=[];seen=set();problems=[];disabled=set()
    reported = {}
    for node in nodes:
        classname=node.get('classname','');name=node.get('name','')
        if not classname.strip() or not name.strip():raise ValueError('JUnit testcase requires classname and name')
        identifier=classname+'::'+name
        if identifier in seen:problems.append('duplicate testcase: '+identifier)
        seen.add(identifier)
        outcomes={tag(child) for child in node if tag(child) in {'failure','error','skipped'}}
        if len(outcomes)>1:problems.append('conflicting testcase outcomes: '+identifier)
        status='error' if 'error' in outcomes else 'failed' if 'failure' in outcomes else 'skipped' if 'skipped' in outcomes else 'passed'
        if any(tag(child) in {'flakyFailure', 'flakyError', 'rerunFailure', 'rerunError'} for child in node):
            problems.append('JUnit contains failed attempt: ' + identifier)
            status = 'failed'
        for attribute in ('status','result'):
            if attribute not in node.attrib:continue
            declared=re.sub(r'[\s_-]','',node.attrib[attribute].lower())
            if declared == 'skipped':
                outcomes.add('skipped')
                if status == 'passed':
                    status = 'skipped'
            elif declared in {'notrun','notexecuted','suppressed','disabled','ignored','pending','cancelled'}:
                if declared=='disabled':disabled.add(node)
                status='not_run';problems.append('testcase explicitly not executed: '+identifier)
            elif declared in {'failed','failure','error','timeout','aborted'}:
                outcomes.add('error' if declared == 'error' else 'failure')
                status='error' if declared=='error' else 'failed';problems.append('testcase declares failure or error: '+identifier)
            elif declared not in {'run','passed','pass','success','successful','completed','complete','ok'}:
                if status == 'passed':
                    status = 'unknown'
                problems.append('unsupported testcase '+attribute+': '+identifier)
        # A reported skip counts once even when the execution status is not_run.
        reported[node] = outcomes
        cases.append(dict(id=identifier,status=status))
    for required in required_tests:
        selected=[case for case in cases if case['id']==required]
        if not selected:problems.append('required testcase missing: '+required)
        elif any(case['status'] in {'skipped','not_run'} for case in selected):problems.append('required testcase skipped: '+required)
    if any(tag(node) in {'failure','error'} for node in document.iter()):problems.append('JUnit report contains failures or errors')
    # Reject contradictory totals when provided, including forged all-green totals.
    uncertain=set()
    for suite in document.iter():
        if tag(suite) not in {'testsuite','testsuites'}:continue
        members=[node for node in suite.iter() if tag(node)=='testcase']
        observed={'tests':len(members), 'disabled':sum(node in disabled for node in members)}
        for outcome,attribute in [('failure','failures'),('error','errors'),('skipped','skipped')]:
            observed[attribute]=sum(outcome in reported[node] for node in members)
        for key,count in observed.items():
            if key in suite.attrib and (not re.fullmatch(r'[0-9]+',suite.attrib[key]) or int(suite.attrib[key])!=count):
                # A contradictory total cannot confirm individual passes.
                uncertain.update(members)
                problems.append('JUnit '+key+' count differs from testcase nodes')
    for node, case in zip(nodes, cases):
        if node in uncertain and case['status']=='passed':
            case['status']='unknown'
    executed=[case['id'] for case in cases if case['status'] in {'passed','failed','error'}]
    if not executed:problems.append('JUnit report contains zero executed testcases')
    return dict(reportDigest=digest(raw),testcases=cases,executedCaseIds=executed,problems=problems)


def product_source_facts(root):
    # HEAD identifies clean files. Hash the actual bytes behind each changed
    # path as well: status alone cannot distinguish two edits to a dirty file.
    status = subprocess.check_output(
        ['git', 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all'],
        cwd=root, timeout=30)
    changes = hashlib.sha256(status)
    for entry in status.split(b'\0'):
        if not entry:
            continue
        path = local(root, os.fsdecode(entry[3:]))
        if path.is_file():
            with path.open('rb') as stream:
                content = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    content.update(chunk)
                changes.update(content.digest())
    return dict(sourceRevision=git(root,'rev-parse','HEAD'), sourceDirty=bool(status),
                sourceChangesDigest='sha256:' + changes.hexdigest())


def _run_product_check(root, check, plan, seen_cases, expected_source=None):
    # Existing .cadence/out exclusion is part of generated products. Never add
    # evidence to source or silently change a consumer's ignore policy here.
    try:git(root,'check-ignore','--no-index','-q','.cadence/out/product-checks/probe')
    except ValueError as exc:raise ValueError('.cadence/out/product-checks must be ignored by Git') from exc
    base=local(root,'.cadence/out/product-checks');base.mkdir(parents=True,exist_ok=True)
    directory=Path(tempfile.mkdtemp(prefix=check['id']+'-',dir=base))
    relative=directory.relative_to(root).as_posix()
    record=dict(name='product-'+check['id']+'-command',id=check['id'],area=check['area'],
                status='failed',command=check['command'],requiredTests=check['requiredTests'],
                verificationPlan=plan['path'],planDigest=plan['digest'],qualification=False,
                outputDirectory=relative,reportPath=relative+'/junit.xml',stdoutPath=relative+'/stdout.log',
                stderrPath=relative+'/stderr.log',receiptPath=relative+'/result.json',
                startedAt=datetime.now(timezone.utc).isoformat(),exitCode=None)
    try:
        source = product_source_facts(root)
        record.update(source)
        if expected_source is not None and source != expected_source:
            raise ValueError('source inputs changed between product checks')
        if digest(bounded_input(local(root,plan['path']),PRODUCT_PLAN_LIMIT))!=plan['digest']:
            raise ValueError('selected verification plan changed before execution')
        command=local(root,check['command']);record['commandDigest']=digest(read(command))
        environment=os.environ.copy();environment['DAS_TEST_REPORT']=str(directory/'junit.xml')
        with (directory/'stdout.log').open('wb') as stdout,(directory/'stderr.log').open('wb') as stderr:
            result=subprocess.run([str(command)],cwd=root,env=environment,stdout=stdout,stderr=stderr,timeout=300,check=False)
        record['exitCode']=result.returncode
        problems=[]
        if result.returncode:
            parts=[]
            for name in ('stdout.log','stderr.log'):
                with (directory/name).open('rb') as stream:parts.append(stream.read(8192).decode('utf-8',errors='replace').strip())
            label='product frontend checks failed' if check['area']=='frontend' else 'product '+check['id']+' checks failed'
            problems.append(f'{label} (exit {result.returncode}): '+'\n'.join(part for part in parts if part))
        try:
            report=read_product_test_report(local(root,record['reportPath']),check['requiredTests'])
            problems.extend(report.pop('problems'));record.update(report)
        except (ValueError,OSError,TypeError,ET.ParseError) as exc:problems.append(str(exc))
        repeated=seen_cases & set(record.get('executedCaseIds',[]))
        if repeated:problems.append('duplicate executed testcase across checks: '+', '.join(sorted(repeated)))
        if problems:raise ValueError('; '.join(problems))
        if digest(bounded_input(local(root,plan['path']),PRODUCT_PLAN_LIMIT))!=plan['digest']:
            raise ValueError('selected verification plan changed during execution')
        record['status']='passed'
    except (ValueError,OSError,TypeError,subprocess.SubprocessError,ET.ParseError) as exc:
        record['problem']=str(exc)
    finally:
        try:
            record['sourceAfter']=product_source_facts(root)
            if plan['scenarios']:
                current = load_product_check_plan(root, plan['path'])
                if current['scenarios'] != plan['scenarios']:
                    raise ValueError('scenario sources changed during product check')
            if record.get('sourceRevision')!=record['sourceAfter']['sourceRevision']:
                raise ValueError('source HEAD changed during product check')
            if 'commandDigest' in record and digest(read(local(root,check['command'])))!=record['commandDigest']:
                raise ValueError('product check command changed during execution')
            if digest(bounded_input(local(root,plan['path']),PRODUCT_PLAN_LIMIT))!=plan['digest']:
                raise ValueError('selected verification plan changed during execution')
            if record.get('sourceChangesDigest') != record['sourceAfter']['sourceChangesDigest']:
                raise ValueError('source inputs changed during product check')
        except (ValueError,OSError,subprocess.SubprocessError) as exc:
            record['status']='failed';record['problem']='; '.join(part for part in (record.get('problem'),str(exc)) if part)
        record['finishedAt']=datetime.now(timezone.utc).isoformat()
        # A failed command may still have produced useful report bytes. Retain
        # their digest without treating them as a passing test result.
        if 'reportDigest' not in record:
            try:record['reportDigest']=digest(bounded_input(local(root,record['reportPath']),PRODUCT_REPORT_LIMIT))
            except (ValueError,OSError):pass
        record['scenarios'] = _scenario_results(plan['scenarios'], record)
        write_json(local(root,record['receiptPath']),record)
    return record


def run_product_checks(root, verification_plan, *, has_ui=False):
    root=Path(root).resolve();plan=load_product_check_plan(root,verification_plan,has_ui=has_ui)
    results=[];seen=set()
    for check in plan['checks']:
        if results and results[-1]['status']!='passed':
            results.append(dict(name='product-'+check['id']+'-command',id=check['id'],area=check['area'],
                                status='not_run',command=check['command'],qualification=False))
            results[-1]['scenarios'] = _scenario_results(plan['scenarios'], results[-1])
            continue
        expected_source = results[0]['sourceAfter'] if results else None
        result=_run_product_check(root,check,plan,seen,expected_source);results.append(result)
        seen.update(result.get('executedCaseIds',[]))
    return dict(ok=all(item['status']=='passed' for item in results),checks=results,
                verificationPlan=plan['path'],planDigest=plan['digest'],qualification=False)


def run_frontend(root, verification_plan=None):
    """Legacy entry: an exit code alone cannot establish a frontend pass."""
    root=Path(root).resolve();plan=load_product_check_plan(root,verification_plan,has_ui=True)
    check=next(check for check in plan['checks'] if check['area']=='frontend')
    result=_run_product_check(root,check,plan,set())
    if result['status']!='passed':raise ValueError(result['problem'])
    return result


def check_runtime_selection(root,state):
    expected=state['selectedSources']['runtime']
    lock=load(root/'tooling_lock.json')
    original=load(root/'tooling/das/suite/suite_version_closure.json')
    derived=load(root/'tooling/das/suite_version_closure.json')
    for observed in (lock['verifyRuntime'],original['refs']['verifyRuntime'],derived['refs']['verifyRuntime']):
        if observed!=expected:
            raise ValueError('product runtime selection differs: expected '+json.dumps(expected,sort_keys=True)+', observed '+json.dumps(observed,sort_keys=True))


@contextmanager
def runtime_guard(root, *, exclusive=False):
    import fcntl
    root=Path(root).resolve()
    guard_dir=local(root,'.cadence/tmp');guard_dir.mkdir(parents=True,exist_ok=True)
    descriptor=os.open(guard_dir/'install.guard',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(descriptor,'r+b') as guard:
        fcntl.flock(guard.fileno(),fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield guard.fileno()


def installed(root):
    root=Path(root).resolve()
    with runtime_guard(root):
        return _installed(root)


def _installed(root):
    state=load(root/STATE);check_runtime_selection(root,state)
    base=local(root,VENDOR);record=load(base/'.dasops-install.json')
    if record['runtime']!=state['selectedSources']['runtime']:
        raise ValueError('installed runtime source differs: expected '+json.dumps(state['selectedSources']['runtime'],sort_keys=True)+', observed '+json.dumps(record['runtime'],sort_keys=True))
    for path,expected in state['resourceDigests'].items():
        observed=digest(read(local(base,path)))
        if observed!=expected:raise ValueError(f'installed resource changed: {path}: expected {expected}, observed {observed}')
    binary=local(base,record['binaryPath'])
    observed=digest(read(binary))
    if observed!=record['binaryDigest']:raise ValueError(f"installed binary differs: expected {record['binaryDigest']}, observed {observed}")
    proc=subprocess.run([str(binary),'version','--json'],capture_output=True,text=True,timeout=10)
    if proc.returncode:raise ValueError('installed version check failed')
    identity=json.loads(proc.stdout)
    if not isinstance(identity,dict):raise ValueError('native identity must be a JSON object')
    expected=dict(binarySha256=record['binaryDigest'],releaseVersion=record['releaseVersion'],sourceModified=False,sourceRevision=record['runtime']['pinValue'])
    observed={key:identity.get(key) for key in expected}
    if observed!=expected or identity.get('sourceModified') is not False:
        raise ValueError('native binary/source identity differs: expected '+json.dumps(expected,sort_keys=True)+', observed '+json.dumps(observed,sort_keys=True))
    return binary


def run_native(root,args):
    root=Path(root).resolve()
    with runtime_guard(root) as guard:
        return subprocess.run([str(_installed(root)),*args],cwd=root,check=False,pass_fds=(guard,)).returncode


def install(root, suite, force=False):
    root=Path(root).resolve()
    with runtime_guard(root,exclusive=True):
        return _install_locked(root,suite,force)


def _install_locked(root, suite, force=False):
    root=Path(root).resolve();suite,modules,_=suite_inputs(suite);source=modules['cadence-oss'];state=load(root/STATE)
    check_runtime_selection(root,state)
    if git(source,'rev-parse','HEAD')!=state['selectedSources']['runtime']['pinValue']:raise ValueError('install source differs from selected runtime')
    selected=load(suite/'suite_version_closure.json')['refs']['verifyRuntime']
    if selected!=state['selectedSources']['runtime']:
        raise ValueError('install runtime reference differs: expected '+json.dumps(state['selectedSources']['runtime'],sort_keys=True)+', observed '+json.dumps(selected,sort_keys=True))
    if resource_manifest(source)!=state['resourceDigests']:raise ValueError('install resources differ from planned runtime')
    target=local(root,VENDOR)
    if target.exists() and not force:raise ValueError('runtime already installed; use --force explicitly')
    if target.exists() and not target.is_dir():raise ValueError('runtime installation must be a directory')
    initial=target.stat() if target.exists() else None
    target.parent.mkdir(parents=True,exist_ok=True)
    temp=tempfile.mkdtemp(prefix='.cadence-install-',dir=target.parent)
    preserve=False
    try:
        staged=Path(temp)/'new';staged.mkdir()
        # Copy only files belonging to the pinned commit, not Git databases or caches.
        for name in [*state['resourceDigests'], 'VERSION', 'LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md']:
            data=read(local(source,name));dest=staged/name;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(data)
        binary=staged/'.cadence/bin/cadence';binary.parent.mkdir(parents=True)
        # Build in the fixed Git checkout so Go can bind the actual source revision.
        proc=subprocess.run(['go','build','-buildvcs=true','-trimpath','-o',str(binary),'./cmd/cadence'],cwd=source/'cadence-core',check=False)
        if proc.returncode:raise ValueError('Cadence build failed; previous install retained')
        release=read(source/'VERSION').decode().strip()
        record=dict(runtime=state['selectedSources']['runtime'],releaseVersion=release,binaryPath='.cadence/bin/cadence',binaryDigest=digest(read(binary)))
        for path,expected in state['resourceDigests'].items():
            if digest(read(staged/path))!=expected:raise ValueError('staged resource changed')
        identity=json.loads(subprocess.check_output([str(binary),'version','--json'],text=True,timeout=10))
        if not isinstance(identity,dict):raise ValueError('built native identity must be a JSON object')
        if identity['sourceModified'] is not False or identity['sourceRevision']!=record['runtime']['pinValue'] or identity['releaseVersion']!=release or identity['binarySha256']!=record['binaryDigest']:
            raise ValueError('built runtime identity differs; previous install retained')
        record['platform'] = {key:identity[key] for key in ('goos','goarch','goVersion')}
        write_json(staged/'.dasops-install.json',record)
        previous=Path(temp)/'previous'
        local(root,VENDOR)
        if initial is not None:
            current=target.stat()
            if (current.st_dev,current.st_ino)!=(initial.st_dev,initial.st_ino):
                raise ValueError('runtime destination changed; previous content retained')
            target.rename(previous)
        try:_publish(staged,target)
        except (OSError,ValueError):
            if previous.exists():
                try: _publish(previous,target)
                except (OSError,ValueError) as exc:
                    preserve=True
                    raise PublicationRecoveryRequired('restore the preserved previous installation at '+str(previous)) from exc
            raise
    finally:
        if not preserve: shutil.rmtree(temp)
    return record


def main(argv=None):
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['verify','install','run']);parser.add_argument('--repo-root',required=True)
    parser.add_argument('--scope',choices=['scaffold','full'],default='full');parser.add_argument('--from-suite');parser.add_argument('--force',action='store_true');parser.add_argument('--tier',choices=['oss'],default='oss')
    parser.add_argument('--verification-plan',help='Selected openspec/changes/<change-id>/verification_plan.md containing product checks and required JUnit cases')
    args,rest=parser.parse_known_args(argv);root=Path(args.repo_root).resolve()
    try:
        if args.action=='run':return run_native(root,rest[1:] if rest[:1]==['--'] else rest)
        if rest:parser.error('unexpected arguments')
        if args.action=='install':
            if not args.from_suite:raise ValueError('install requires the selected --from-suite workspace')
            print(json.dumps(install(root,args.from_suite,args.force),indent=2));return 0
        result=verify(root,args.scope,verification_plan=args.verification_plan);print(json.dumps(result,indent=2));return 0 if result['ok'] else 1
    except (ValueError,OSError,KeyError,TypeError,PublicationRecoveryRequired,subprocess.SubprocessError) as exc:
        print('DAS scaffold: '+str(exc),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
