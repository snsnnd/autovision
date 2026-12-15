"""Static registry, discovery, and parser drift contracts (no host needed)."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry as registry


class CommandRegistryTests(unittest.TestCase):
    def test_parser_and_registry_are_one_to_one(self) -> None:
        from vision_cli.cli import build_parser

        parser = build_parser()
        registry.validate_parser_registry(parser)
        rows = registry.parser_command_metadata(parser)
        self.assertEqual(len(rows), len(registry.COMMAND_REGISTRY))
        self.assertEqual({r['operation'] for r in rows}, set(registry.COMMAND_REGISTRY))

    def test_every_command_has_an_existing_owner_and_effect_declaration(self) -> None:
        owners: dict[str, set[str]] = {}
        for spec in registry.list_command_specs():
            with self.subTest(operation=spec.operation):
                filename, symbol = spec.owner.split(':')
                if filename not in owners:
                    tree = ast.parse((ROOT / filename).read_text(encoding='utf-8'))
                    owners[filename] = {
                        n.name for n in tree.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    }
                self.assertIn(symbol, owners[filename])
                self.assertEqual(spec.domain, spec.command[0])
                self.assertTrue(spec.summary)
                self.assertTrue(spec.effect_tier)
                self.assertEqual(spec.mutating, bool(spec.side_effects))

    def test_exact_lookup_and_singleton_action(self) -> None:
        spec = registry.get_command_spec('host.cfg.set')
        self.assertEqual(spec.domain, 'host')
        self.assertEqual(spec.action, 'cfg.set')
        self.assertEqual(spec.command, ('host', 'cfg', 'set'))
        self.assertEqual(registry.get_command_spec('snap').action, '')
        with self.assertRaises(KeyError):
            registry.get_command_spec('host.cfg-set')

    def test_filters_combine_and_unknown_capability_fails_closed(self) -> None:
        selected = registry.list_command_specs(domain='attr', mutating=True, capability='requires_host')
        self.assertTrue(selected)
        self.assertTrue(all(s.domain == 'attr' and s.mutating and s.capability.requires_host for s in selected))
        self.assertEqual(registry.list_command_specs(domain='does-not-exist'), ())
        with self.assertRaisesRegex(ValueError, 'unknown capability'):
            registry.list_capabilities(capability='requires_hots')

    def test_json_discovery_is_sorted_complete_and_detached(self) -> None:
        result = registry.list_capabilities()
        json.loads(json.dumps(result, ensure_ascii=False))
        self.assertEqual(result['schema_version'], 1)
        operations = [row['operation'] for row in result['commands']]
        self.assertEqual(operations, sorted(registry.COMMAND_REGISTRY))
        row = registry.list_capabilities(domain='attr')['commands'][0]
        row['capability']['requires_host'] = 'changed'
        row['command'].append('changed')
        original = registry.get_command_spec(row['operation'])
        self.assertIsInstance(original.capability.requires_host, bool)
        self.assertNotIn('changed', original.command)

    def test_registry_and_records_are_immutable(self) -> None:
        spec = registry.get_command_spec('comp.set')
        with self.assertRaises(TypeError):
            registry.COMMAND_REGISTRY['new'] = spec
        with self.assertRaises(FrozenInstanceError):
            spec.mutating = False
        with self.assertRaises(FrozenInstanceError):
            spec.capability.supports_http = True

    def test_duplicate_and_inconsistent_declarations_are_rejected(self) -> None:
        spec = registry.get_command_spec('comp.set')
        invalid = [
            replace(spec, domain='other'),
            replace(spec, owner=''),
            replace(spec, summary=''),
            replace(spec, mutating=False),
            replace(registry.get_command_spec('comp.get'), supports_preview=True),
            replace(spec, capability=registry.CommandCapability(requires_native=True)),
        ]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                registry.build_registry([bad])
        with self.assertRaisesRegex(ValueError, 'duplicate operation'):
            registry.build_registry([spec, spec])
        with self.assertRaisesRegex(ValueError, 'duplicate command'):
            registry.build_registry([spec, replace(spec, operation='comp.other', action='other')])

    def test_preview_and_runtime_effects_do_not_claim_equivalence(self) -> None:
        offline = registry.get_command_spec('comp.set')
        runtime = registry.get_command_spec('attr.set')
        self.assertTrue(offline.supports_preview and offline.supports_apply)
        self.assertEqual(offline.effect_tier, 'applied_to_disk')
        self.assertFalse(runtime.supports_apply)
        self.assertIn('queue_persist', runtime.side_effects)
        self.assertIn('runtime', runtime.state)
        self.assertNotEqual(offline.effect_tier, runtime.effect_tier)

    def test_opaque_execution_is_not_advertised_as_read_only_or_global_apply(self) -> None:
        for operation in ('flow.run', 'daemon.exec', 'attr.cmd', 'hub.runner_run'):
            spec = registry.get_command_spec(operation)
            with self.subTest(operation=operation):
                self.assertTrue(spec.mutating)
                self.assertEqual(spec.effect_tier, 'dynamic')
                self.assertIn('delegated_effects', spec.side_effects)
                self.assertFalse(spec.supports_apply)
                self.assertFalse(spec.supports_preview)

    def test_artifact_device_and_lifecycle_effects_are_not_hidden(self) -> None:
        for operation in (
            'project.share', 'project.blueprint_export', 'algo.bench', 'attr.checkpoint',
            'buffer.collage', 'cam.preview', 'comm.tcp_test', 'daemon.start', 'collect.once',
            'snap', 'attr.sample', 'hub.job', 'hub.deployment',
        ):
            with self.subTest(operation=operation):
                self.assertTrue(registry.get_command_spec(operation).mutating)
        for operation in ('comp.get', 'project.validate', 'host.status', 'attr.get'):
            self.assertFalse(registry.get_command_spec(operation).mutating)

    def test_apply_flag_does_not_imply_pure_preview(self) -> None:
        evaluation = registry.get_command_spec('buffer.baseline_run')
        self.assertTrue(evaluation.supports_apply)
        self.assertFalse(evaluation.supports_preview)
        self.assertIn('host_lifecycle', evaluation.side_effects)
        self.assertTrue(registry.get_command_spec('host.start').supports_preview)
        self.assertFalse(registry.get_command_spec('host.start').supports_apply)

    def test_routing_capabilities_are_not_transport_aliases(self) -> None:
        native = registry.get_command_spec('host.native_state').capability
        sandbox = registry.get_command_spec('algo.bench').capability
        self.assertTrue(native.requires_host and native.requires_native and native.supports_native)
        self.assertFalse(native.supports_http or native.supports_sandbox)
        self.assertTrue(sandbox.supports_sandbox and sandbox.requires_native)
        self.assertFalse(sandbox.requires_host)
        self.assertFalse(registry.get_command_spec('daemon.exec').capability.supports_daemon)

    def test_new_parser_operation_without_metadata_is_rejected(self) -> None:
        parser = argparse.ArgumentParser()
        parser.add_subparsers().add_parser('unknown').set_defaults(op='unknown.run', handler=lambda a: None)
        with self.assertRaisesRegex(ValueError, 'missing metadata.*unknown.run'):
            registry.validate_parser_registry(parser)
        self.assertNotIn('unknown.run', {r['operation'] for r in registry.list_capabilities()['commands']})

    def test_parser_duplicates_and_stale_metadata_are_rejected(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers()
        for name in ('first', 'second'):
            sub.add_parser(name).set_defaults(op='snap')
        with self.assertRaisesRegex(ValueError, 'duplicate parser operations'):
            registry.validate_parser_registry(parser)
        with self.assertRaisesRegex(ValueError, 'stale metadata'):
            registry.validate_parser_registry(argparse.ArgumentParser())

    def test_parser_help_and_apply_drift_are_rejected(self) -> None:
        from vision_cli.cli import build_parser

        parser = build_parser()
        # Alter the parser only; neither test calls a domain handler.
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        help_entry = next(a for a in sub._choices_actions if a.dest == 'snap')
        help_entry.help = 'drifted help'
        sub.choices['snap'].add_argument('--apply', action='store_true')
        with self.assertRaisesRegex(ValueError, 'snap: summary differs.*snap: supports_apply differs'):
            registry.validate_parser_registry(parser)

    def test_handler_without_operation_is_rejected(self) -> None:
        parser = argparse.ArgumentParser()
        parser.set_defaults(handler=lambda a: None)
        with self.assertRaisesRegex(ValueError, 'handler without operation'):
            registry.parser_command_metadata(parser)

    def test_import_and_queries_do_not_load_cli_or_heavy_domains(self) -> None:
        code = (
            'import sys; from vision_cli import command_registry as r; '
            'r.list_capabilities(); r.command_index(); '
            'blocked = [m for m in sys.modules if m.startswith("vision_cli.domains") '
            'or m in ("vision_cli.cli", "vision_cli.catalog", "vision_cli.daemon", '
            '"vision_cli.host_client", "vision_cli.native_client")]; '
            'assert not blocked, blocked'
        )
        result = subprocess.run(
            [sys.executable, '-c', code], cwd=ROOT, capture_output=True,
            text=True, encoding='utf-8', errors='replace',
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_effect_tier_and_state_filters_combine_and_fail_closed(self) -> None:
        disk = registry.list_command_specs(effect_tier='applied_to_disk')
        self.assertTrue(disk)
        self.assertTrue(all(s.effect_tier == 'applied_to_disk' for s in disk))
        runtime = registry.list_command_specs(domain='attr', state='runtime')
        self.assertTrue(runtime)
        self.assertTrue(all(s.domain == 'attr' and 'runtime' in s.state for s in runtime))
        combined = registry.list_command_specs(state='project', mutating=True)
        self.assertTrue(combined)
        self.assertTrue(all('project' in s.state and s.mutating for s in combined))
        self.assertEqual(
            [row['operation'] for row in registry.list_capabilities(effect_tier='applied_to_disk')['commands']],
            [s.operation for s in disk],
        )
        with self.assertRaisesRegex(ValueError, 'unknown effect_tier'):
            registry.list_capabilities(effect_tier='applied_everywhere')
        with self.assertRaisesRegex(ValueError, 'unknown state'):
            registry.list_capabilities(state='galaxy')

    def test_capability_summary_is_deterministic_json_safe_and_complete(self) -> None:
        summary = registry.capability_summary()
        self.assertEqual(summary, registry.capability_summary())
        json.loads(json.dumps(summary, ensure_ascii=False))
        domains = summary['domains']
        self.assertEqual(list(domains), sorted(domains))
        expected_domains = sorted({s.domain for s in registry.list_command_specs()})
        self.assertEqual(list(domains), expected_domains)
        capability_names = sorted(f.name for f in fields(registry.CommandCapability))
        for domain, row in domains.items():
            with self.subTest(domain=domain):
                specs = registry.list_command_specs(domain=domain)
                self.assertEqual(row['command_count'], len(specs))
                self.assertEqual(row['mutating_count'], sum(1 for s in specs if s.mutating))
                self.assertEqual(list(row['capabilities']), capability_names)
                for name in capability_names:
                    self.assertEqual(
                        row['capabilities'][name],
                        sum(1 for s in specs if getattr(s.capability, name)),
                    )
        totals = summary['totals']
        self.assertEqual(totals['command_count'], len(registry.COMMAND_REGISTRY))
        self.assertEqual(
            totals['mutating_count'],
            sum(1 for s in registry.list_command_specs() if s.mutating),
        )
        for name in capability_names:
            self.assertEqual(
                totals['capabilities'][name],
                sum(1 for s in registry.list_command_specs() if getattr(s.capability, name)),
            )

    def test_docs_and_skill_index_is_deterministic_and_registry_driven(self) -> None:
        index = registry.command_index(domain='comp')
        self.assertEqual(index, registry.command_index(domain='comp'))
        self.assertIn('`comp set` | `comp.set`', index)
        self.assertNotIn('`attr.set`', index)
        self.assertEqual(len(index.splitlines()), len(registry.list_command_specs(domain='comp')) + 2)

    def test_flow_run_recovery_operations_are_declared_without_apply(self) -> None:
        expected = {
            'flow.inspect': ('flow', 'inspect', 'vision_cli/domains/flow.py:flow_inspect'),
            'flow.resume': ('flow', 'resume', 'vision_cli/domains/flow.py:flow_resume'),
            'flow.cancel': ('flow', 'cancel', 'vision_cli/domains/flow.py:flow_cancel'),
            'flow.runs': ('flow', 'runs', 'vision_cli/domains/flow.py:flow_runs'),
        }
        for operation, (domain, action, owner) in expected.items():
            with self.subTest(operation=operation):
                spec = registry.get_command_spec(operation)
                self.assertEqual((spec.domain, spec.action, spec.owner), (domain, action, owner))
                self.assertEqual(spec.command, (domain, action))
                self.assertTrue(spec.summary)
                self.assertFalse(spec.supports_apply)
                self.assertFalse(spec.supports_preview)
        self.assertTrue(registry.get_command_spec('flow.inspect').mutating is False)
        self.assertFalse(registry.get_command_spec('flow.runs').mutating)
        self.assertTrue(registry.get_command_spec('flow.cancel').mutating)
        self.assertTrue(registry.get_command_spec('flow.resume').mutating)


if __name__ == '__main__':
    unittest.main()
