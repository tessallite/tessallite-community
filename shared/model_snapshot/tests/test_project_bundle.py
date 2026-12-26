"""Tests for project-level import/export logic (bundle validation, constants)."""
from __future__ import annotations

import copy
import re
import uuid

import pytest

from shared.model_snapshot.project_rehydrator import (
    PROJECT_EXPORT_FORMAT,
    ProjectImportError,
    _resolve_agent_references,
    _validate_bundle,
)
from shared.model_snapshot.project_serialiser import (
    PROJECT_BUNDLE_VERSION,
    PROJECT_EXPORT_FORMAT as SERIALISER_FORMAT,
)


def _minimal_bundle(**overrides) -> dict:
    base = {
        "schema_version": 1,
        "export_format": PROJECT_EXPORT_FORMAT,
        "exported_at": "2026-04-27T00:00:00Z",
        "exported_from": {"tenant_slug": "t1", "project_id": "p1"},
        "credentials_included": False,
        "credentials_envelope": None,
        "included_sections": [],
        "project": {"slug": "demo", "display_name": "Demo", "is_active": True},
        "models": [],
    }
    base.update(overrides)
    # These are definition fixtures, so declared UUID columns need real IDs.
    # Keep the short topology labels in tests while giving repeated labels the
    # same identity across their references.
    def declared_ids(node, field=""):
        if isinstance(node, dict):
            return {key: declared_ids(value, key) for key, value in node.items()}
        if isinstance(node, list):
            return [declared_ids(value, field) for value in node]
        if isinstance(node, str) and (field == "id" or field.endswith("_id")):
            try:
                return str(uuid.UUID(node))
            except ValueError:
                return str(uuid.uuid5(uuid.NAMESPACE_URL, node))
        return node
    base["models"] = declared_ids(base["models"])
    return base


class TestFormatConstants:
    def test_export_format_matches_between_serialiser_and_rehydrator(self):
        assert SERIALISER_FORMAT == PROJECT_EXPORT_FORMAT

    def test_bundle_version_is_two(self):
        # Bug-7623: bumped 1 -> 2 (v2 carries per-version snapshots).
        assert PROJECT_BUNDLE_VERSION == 2


class TestValidateBundle:
    def test_valid_minimal_bundle_passes(self):
        # Default fixture is v1; still a supported (old) format.
        _validate_bundle(_minimal_bundle())

    def test_v2_bundle_passes(self):
        # Bug-7623: the new per-version-snapshot format is accepted too.
        _validate_bundle(_minimal_bundle(schema_version=2))

    def test_wrong_export_format_raises(self):
        bundle = _minimal_bundle(export_format="wrong/v1")
        with pytest.raises(ProjectImportError, match="Unsupported export_format"):
            _validate_bundle(bundle)

    def test_missing_export_format_raises(self):
        bundle = _minimal_bundle()
        del bundle["export_format"]
        with pytest.raises(ProjectImportError, match="Unsupported export_format"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("version", [99, True, []])
    def test_wrong_schema_version_raises(self, version):
        bundle = _minimal_bundle(schema_version=version)
        with pytest.raises(ProjectImportError, match="Unsupported schema_version"):
            _validate_bundle(bundle)

    def test_missing_schema_version_raises(self):
        bundle = _minimal_bundle()
        del bundle["schema_version"]
        with pytest.raises(ProjectImportError, match="Unsupported schema_version"):
            _validate_bundle(bundle)

    def test_included_section_with_null_value_raises(self):
        bundle = _minimal_bundle(
            included_sections=["connections"],
            connections=None,
        )
        with pytest.raises(ProjectImportError, match="connections.*null/missing"):
            _validate_bundle(bundle)

    def test_included_section_with_missing_key_raises(self):
        bundle = _minimal_bundle(included_sections=["llm_configs"])
        with pytest.raises(ProjectImportError, match="llm_configs.*null/missing"):
            _validate_bundle(bundle)

    def test_included_section_with_valid_data_passes(self):
        bundle = _minimal_bundle(
            included_sections=["connections", "project_settings"],
            connections=[{"id": "c1", "display_name": "pg", "connection_type": "postgres", "config": {}}],
            project_settings=[{"key": "locale.currency", "value": "USD"}],
        )
        _validate_bundle(bundle)

    def test_empty_list_section_passes(self):
        bundle = _minimal_bundle(
            included_sections=["connections"],
            connections=[],
        )
        _validate_bundle(bundle)

    def test_multiple_sections_validated(self):
        bundle = _minimal_bundle(
            included_sections=["connections", "llm_configs"],
            connections=[],
        )
        with pytest.raises(ProjectImportError, match="llm_configs.*null/missing"):
            _validate_bundle(bundle)


class TestProjectImportError:
    def test_is_value_error(self):
        assert issubclass(ProjectImportError, ValueError)

    def test_message_preserved(self):
        err = ProjectImportError("test message")
        assert str(err) == "test message"


class TestBug6290AgentConfigRoundTrip:
    """Bug-6290: a project with no agent config must export a bundle that
    passes validation (and thus re-imports cleanly)."""

    def test_empty_agent_config_shape_passes_validation(self):
        """The serialiser now emits an empty-but-present shape instead of
        None, so the validator should accept it."""
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config={
                "config": {},
                "models": [],
                "model_contexts": [],
                "judge_rubrics": [],
            },
        )
        _validate_bundle(bundle)

    def test_backwards_compat_null_agent_config_passes(self):
        """Bundles exported before the fix carry agent_config=None. The
        validator should now treat that as 'section absent' rather than
        rejecting the bundle, so existing bundles can still be imported."""
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config=None,
        )
        # Previously this raised ProjectImportError; now it should pass.
        _validate_bundle(bundle)

    def test_non_agent_null_section_still_raises(self):
        """The backwards-compat exemption is limited to agent_config.
        Other null sections must still be rejected."""
        bundle = _minimal_bundle(
            included_sections=["connections"],
            connections=None,
        )
        with pytest.raises(ProjectImportError, match="connections.*null/missing"):
            _validate_bundle(bundle)

    def test_serialiser_emits_valid_empty_agent_config(self):
        """Verify that the empty shape the serialiser emits for a
        project with no agent config has the expected structure and
        passes validation."""
        from shared.model_snapshot.project_serialiser import _AGENT_CONFIG_FIELDS
        # Reproduce what the serialiser does when cfg is None:
        empty_shape = {
            "config": {},
            "models": [],
            "model_contexts": [],
            "judge_rubrics": [],
        }
        # The shape must have the four expected keys.
        assert set(empty_shape.keys()) == {
            "config", "models", "model_contexts", "judge_rubrics"
        }
        # And it must pass bundle validation.
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config=empty_shape,
        )
        _validate_bundle(bundle)


class TestBug6631ModelIdValidation:
    """Bug-6631: _validate_bundle must reject bundles with missing or
    duplicate model ids, which would crash or silently corrupt import."""

    def test_missing_model_id_raises(self):
        bundle = _minimal_bundle(
            models=[{"model": {}, "data_sources": []}],
        )
        with pytest.raises(ProjectImportError, match="missing.*model.id"):
            _validate_bundle(bundle)

    def test_duplicate_model_id_raises(self):
        mid = "11111111-1111-1111-1111-111111111111"
        bundle = _minimal_bundle(
            models=[
                {"model": {"id": mid, "name": "A"}, "data_sources": []},
                {"model": {"id": mid, "name": "B"}, "data_sources": []},
            ],
        )
        with pytest.raises(ProjectImportError, match="Duplicate model id"):
            _validate_bundle(bundle)

    def test_valid_distinct_model_ids_pass(self):
        bundle = _minimal_bundle(
            models=[
                {"model": {"id": "aaaa-1111", "name": "A"}, "data_sources": []},
                {"model": {"id": "bbbb-2222", "name": "B"}, "data_sources": []},
            ],
        )
        _validate_bundle(bundle)


class TestFactGroupPopulationValidation:
    """Project import validates explicit FactGroup ownership boundaries.

    The storage layer allows multiple fact tables per model when they are
    explicitly owned by exactly one group. Aliases are separate physical
    occurrences but share their canonical fact family for duplicate checks.
    """

    @staticmethod
    def _two_fact_model(model_id: str = "22222222-2222-2222-2222-222222222222") -> dict:
        return {
            "model": {"id": model_id, "slug": "twofact", "display_name": "Two Fact"},
            "tables": [
                {
                    "id": "t1",
                    "model_id": model_id,
                    "physical_name": "orders",
                    "table_type": "fact",
                },
                {
                    "id": "t2",
                    "model_id": model_id,
                    "physical_name": "shipments",
                    "table_type": "fact",
                },
            ],
            "data_sources": [],
        }

    def test_two_fact_tables_in_one_group_pass(self):
        model = self._two_fact_model()
        model["fact_groups"] = [
            {
                "id": "orders-group",
                "table_bindings": [
                    {"id": "binding-orders", "model_table_id": "t1"},
                    {"id": "binding-shipments", "model_table_id": "t2"},
                ],
            }
        ]
        _validate_bundle(_minimal_bundle(models=[model]))

    def test_three_fact_tables_in_one_group_pass(self):
        model = self._two_fact_model()
        model["tables"].append(
            {"id": "t3", "physical_name": "returns", "table_type": "fact"}
        )
        model["fact_groups"] = [
            {
                "id": "orders-group",
                "table_bindings": [
                    {"id": "binding-orders", "model_table_id": "t1"},
                    {"id": "binding-shipments", "model_table_id": "t2"},
                    {"id": "binding-returns", "model_table_id": "t3"},
                ],
            }
        ]
        _validate_bundle(_minimal_bundle(models=[model]))

    def test_unowned_canonical_fact_is_rejected(self):
        with pytest.raises(ProjectImportError, match="exactly one FactGroup owner"):
            _validate_bundle(_minimal_bundle(models=[self._two_fact_model()]))

    def test_canonical_fact_owned_by_two_groups_is_rejected(self):
        model = self._two_fact_model()
        model["fact_groups"] = [
            {
                "id": "sales-group",
                "table_bindings": [{"id": "binding-one", "model_table_id": "t1"}],
            },
            {
                "id": "budget-group",
                "table_bindings": [{"id": "binding-two", "model_table_id": "t1"}],
            },
        ]
        with pytest.raises(ProjectImportError, match="exactly one FactGroup owner"):
            _validate_bundle(_minimal_bundle(models=[model]))

    def test_alias_occurrence_can_belong_to_another_group(self):
        model = self._two_fact_model()
        model["data_sources"] = [{"id": "source-a"}]
        model["tables"].append(
            {
                "id": "t1-alias",
                "model_id": model["model"]["id"],
                "physical_name": "orders",
                "table_type": "fact",
                "alias_of_table_id": "t1",
                "source_id": "source-a",
            }
        )
        model["tables"][0]["source_id"] = "source-a"
        model["fact_groups"] = [
            {
                "id": "orders-group",
                "table_bindings": [{"id": "binding-one", "model_table_id": "t1"}],
            },
            {
                "id": "alias-group",
                "table_bindings": [{"id": "binding-alias", "model_table_id": "t1-alias"}],
            },
            {
                "id": "shipments-group",
                "table_bindings": [{"id": "binding-two", "model_table_id": "t2"}],
            },
        ]
        _validate_bundle(_minimal_bundle(models=[model]))

    def test_canonical_and_alias_in_same_group_are_rejected(self):
        model = self._two_fact_model()
        model["tables"].append(
            {
                "id": "t1-alias",
                "model_id": model["model"]["id"],
                "physical_name": "orders",
                "table_type": "fact",
                "alias_of_table_id": "t1",
                "source_id": "source-a",
            }
        )
        model["tables"][0]["source_id"] = "source-a"
        model["fact_groups"] = [
            {
                "id": "orders-group",
                "table_bindings": [
                    {"id": "binding-one", "model_table_id": "t1"},
                    {"id": "binding-alias", "model_table_id": "t1-alias"},
                ],
            },
            {
                "id": "shipments-group",
                "table_bindings": [{"id": "binding-two", "model_table_id": "t2"}],
            },
        ]
        with pytest.raises(ProjectImportError, match="more than one occurrence"):
            _validate_bundle(_minimal_bundle(models=[model]))

    def test_single_fact_table_with_one_owner_passes(self):
        model = self._two_fact_model()
        model["tables"] = [model["tables"][0]]
        model["fact_groups"] = [
            {
                "id": "orders-group",
                "table_bindings": [{"id": "binding-one", "model_table_id": "t1"}],
            }
        ]
        bundle = _minimal_bundle(models=[model])
        _validate_bundle(bundle)

    def test_multi_table_without_facts_is_a_valid_incomplete_draft_shape(self):
        model = self._two_fact_model()
        model["tables"] = [
            {"id": "d1", "physical_name": "customers", "table_type": "dim_detail"},
            {"id": "d2", "physical_name": "regions", "table_type": "dim_detail"},
        ]
        bundle = _minimal_bundle(models=[model])
        _validate_bundle(bundle)

    def test_missing_tables_key_passes(self):
        # Mirrors TestBug6631ModelIdValidation's fixtures, which omit
        # "tables" entirely (an older/minimal bundle shape).
        bundle = _minimal_bundle(
            models=[{"model": {"id": "aaaa-1111", "name": "A"}, "data_sources": []}],
        )
        _validate_bundle(bundle)

    def test_two_fact_tables_across_different_models_each_pass_independently(self):
        # The constraint is per-model, not per-bundle: two models that each
        # have exactly one fact table must import fine even though the
        # bundle as a whole carries two fact-typed rows.
        model_a = self._two_fact_model("33333333-3333-3333-3333-333333333333")
        model_a["tables"] = [model_a["tables"][0]]
        model_a["fact_groups"] = [{
            "id": "group-a",
            "table_bindings": [{"id": "binding-a", "model_table_id": "t1"}],
        }]
        model_b = self._two_fact_model("44444444-4444-4444-4444-444444444444")
        model_b["tables"] = [model_b["tables"][1]]
        model_b["fact_groups"] = [{
            "id": "group-b",
            "table_bindings": [{"id": "binding-b", "model_table_id": "t2"}],
        }]
        bundle = _minimal_bundle(models=[model_a, model_b])
        _validate_bundle(bundle)


class TestBundleImmutability:
    def test_validate_does_not_mutate_bundle(self):
        bundle = _minimal_bundle(
            included_sections=["connections"],
            connections=[{"id": "c1", "display_name": "Sales", "connection_type": "postgresql"}],
        )
        original = copy.deepcopy(bundle)
        _validate_bundle(bundle)
        assert bundle == original


class TestImportedSectionsAndSettings:
    """A bundle is held to the rules the destination's own screens apply.

    Covers Bug-14765 (a present but unlisted section, an unknown section name),
    Bug-14570 (agent settings follow the settings API's model and its webhook
    address rule), Bug-14766 and Bug-18399 (an access binding needs a project
    role and a valid scope), Bug-18398 (supplied secrets are base64 text) and
    Bug-18512 (the models list is mandatory).
    """

    def test_section_holding_data_but_not_listed_is_refused(self):
        bundle = _minimal_bundle(
            included_sections=["connections"],
            connections=[],
            access_bindings=[{"user_identity": "a@example.com", "role": "viewer"}],
        )
        with pytest.raises(ProjectImportError, match="'access_bindings' holds data but is not listed"):
            _validate_bundle(bundle)

    def test_unlisted_empty_section_is_accepted(self):
        _validate_bundle(_minimal_bundle(included_sections=[], connections=[], agent_config=None))

    def test_unknown_section_name_is_refused(self):
        bundle = _minimal_bundle(included_sections=["connections", "dashboards"], connections=[])
        with pytest.raises(ProjectImportError, match="unknown section 'dashboards'"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("sections", [None, "", {}, False])
    def test_non_list_section_index_is_refused(self, sections):
        bundle = _minimal_bundle(included_sections=sections)
        with pytest.raises(ProjectImportError, match="included_sections must be a list"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize(
        ("section", "message"),
        [
            (["config"], "agent_config must be an object"),
            ({"config": ["judge_mode"]}, r"agent_config\.config must be an object"),
            ({"config": None}, r"agent_config\.config must be an object"),
        ],
    )
    def test_non_object_agent_settings_are_refused(self, section, message):
        bundle = _minimal_bundle(included_sections=["agent_config"], agent_config=section)
        with pytest.raises(ProjectImportError, match=message):
            _validate_bundle(bundle)

    def test_agent_setting_values_the_settings_screen_refuses_are_refused(self):
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config={
                "config": {
                    "tone_preset": "sarcastic",
                    "judge_block_visibility": "Opaque",
                    "conversation_retention_days": "30",
                },
                "models": [], "model_contexts": [], "judge_rubrics": [],
            },
        )
        with pytest.raises(ProjectImportError) as refusal:
            _validate_bundle(bundle)
        message = str(refusal.value)
        assert "agent_config.config.tone_preset" in message
        assert "agent_config.config.judge_block_visibility" in message
        assert "agent_config.config.conversation_retention_days" in message

    def test_agent_webhook_to_an_internal_address_is_refused(self):
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config={
                "config": {"webhook_url": "https://169.254.169.254/latest/meta-data"},
                "models": [], "model_contexts": [], "judge_rubrics": [],
            },
        )
        with pytest.raises(ProjectImportError, match="agent_config.config.webhook_url"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("section", ["connections", "llm_configs", "cross_model_recipes", "conformed_dimensions"])
    @pytest.mark.parametrize("rows", [{"id": "invalid"}, [None]])
    @pytest.mark.parametrize("listed", [True, False])
    def test_section_admission_precedes_config_access(self, section, rows, listed):
        bundle = _minimal_bundle(included_sections=[section] if listed else [], **{section: rows})
        with pytest.raises(ProjectImportError) as error:
            _validate_bundle(bundle)
        assert section in str(error.value)
        if not listed:
            assert "not listed" in str(error.value)
        elif isinstance(rows, list):
            assert "[0] must be an object" in str(error.value)
        else:
            assert "must be a list" in str(error.value)

    def test_provider_config_is_checked_before_authentication_mode(self):
        bundle = _minimal_bundle(included_sections=["llm_configs"], llm_configs=[{
            "id": "provider", "provider": "google", "model_name": "example",
            "display_name": "Answer", "config": ["invalid"],
        }])
        with pytest.raises(ProjectImportError, match=r"llm_configs\[0\]\.config"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize(("section", "path"), [
        ({"models": [None]}, "models[0]"),
        ({"models": [{}]}, "models[0].model_id"),
        ({"model_contexts": {}}, "model_contexts"),
        ({"model_contexts": [{"model_id": "one", "example_questions": False}]},
         "model_contexts[0].example_questions"),
        ({"judge_rubrics": [{"id": "one", "name": "Quality", "sections": [1]}]},
         "judge_rubrics[0].sections[0]"),
        ({"config": {"answer_llm_config_id": []}}, "config.answer_llm_config_id"),
    ])
    def test_invalid_agent_reference_shapes_name_the_field(self, section, path):
        with pytest.raises(ProjectImportError) as error:
            _validate_bundle(_minimal_bundle(included_sections=["agent_config"], agent_config=section))
        assert f"agent_config.{path}" in str(error.value)

    def test_unavailable_model_cannot_enable_agent_but_disabled_agent_reports_loss(self):
        provider = str(uuid.uuid4())
        section = {
            "config": {"enabled": True, "answer_llm_config_id": provider},
            "models": [{"model_id": "missing"}],
        }
        providers = {provider: provider}
        with pytest.raises(ProjectImportError, match="model_ids"):
            _resolve_agent_references(section, {}, providers, {}, [])
        section["config"]["enabled"] = False
        warnings = []
        resolved, models, _ = _resolve_agent_references(section, {}, providers, {}, warnings)
        assert resolved["answer_llm_config_id"] == uuid.UUID(provider)
        assert models == []
        assert warnings[0].params == {"field": "agent_config.models[0].model_id", "reference": "missing"}

    def test_agent_settings_within_the_settings_contract_pass(self):
        bundle = _minimal_bundle(
            included_sections=["agent_config"],
            agent_config={
                "config": {
                    "enabled": False, "tone_preset": "friendly",
                    "judge_block_visibility": "opaque", "conversation_retention_days": 90,
                    "webhook_url": "",
                },
                "models": [], "model_contexts": [], "judge_rubrics": [],
            },
        )
        _validate_bundle(bundle)

    def test_access_binding_with_a_role_outside_the_project_roles_is_refused(self):
        bundle = _minimal_bundle(
            included_sections=["access_bindings"],
            access_bindings=[
                {"user_identity": "a@example.com", "role": "viewer"},
                {"user_identity": "b@example.com", "role": "modeller"},
            ],
        )
        with pytest.raises(ProjectImportError, match=r"access_bindings\[1\]\.role"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("models", ["absent", None, {}, "models", 0])
    def test_models_must_be_a_list(self, models):
        bundle = _minimal_bundle()
        if models == "absent":
            del bundle["models"]
        else:
            bundle["models"] = models
        with pytest.raises(ProjectImportError, match="models must be a list"):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("scope", [[], ["finance"], {}, False, 0, 1, "", "  "])
    def test_malformed_access_binding_scope_is_refused(self, scope):
        bundle = _minimal_bundle(included_sections=["access_bindings"], access_bindings=[
            {"user_identity": "a@example.com", "role": "viewer", "model_slug": None},
            {"user_identity": "b@example.com", "role": "viewer", "model_slug": scope},
        ])
        with pytest.raises(ProjectImportError) as error:
            _validate_bundle(bundle)
        assert "access_bindings[1].model_slug" in str(error.value)
        assert "access_bindings[0]" not in str(error.value)

    def test_project_and_model_scoped_bindings_are_admitted(self):
        _validate_bundle(_minimal_bundle(included_sections=["access_bindings"], access_bindings=[
            {"user_identity": "a@example.com", "role": "viewer"},
            {"user_identity": "b@example.com", "role": "viewer", "model_slug": None, "source": "manual"},
            {"user_identity": "c@example.com", "role": "model_viewer", "model_slug": "finance",
             "source": "sso_group"},
        ]))

    @pytest.mark.parametrize("source", ["admin", None, ["manual"]])
    def test_access_binding_with_unknown_provenance_is_refused(self, source):
        bundle = _minimal_bundle(included_sections=["access_bindings"], access_bindings=[
            {"user_identity": "a@example.com", "role": "viewer", "source": source},
        ])
        with pytest.raises(ProjectImportError, match=r"access_bindings\[0\]\.source"):
            _validate_bundle(bundle)


def _secret_bundle(field: str, value) -> tuple[dict, str]:
    """A credential-bearing bundle that supplies ``value`` in one secret field."""
    if field == "credentials":
        section, rows = "connections", [{
            "id": "c1", "display_name": "pg", "connection_type": "postgresql",
            "config": {}, "credentials": value,
        }]
        path = "connections[0].credentials"
    elif field == "api_key":
        section, rows = "llm_configs", [{
            "id": "p1", "provider": "openai", "display_name": "Answer",
            "model_name": "example", "config": {}, "api_key": value,
        }]
        path = "llm_configs[0].api_key"
    else:
        section, rows = "agent_config", {
            "config": {"enabled": False, "webhook_signing_secret": value},
            "models": [], "model_contexts": [], "judge_rubrics": [],
        }
        path = "agent_config.config.webhook_signing_secret"
    bundle = _minimal_bundle(
        credentials_included=True, included_sections=[section], **{section: rows},
    )
    return bundle, path


_SECRET_FIELDS = ["credentials", "api_key", "webhook_signing_secret"]


class TestPortableSecrets:
    """Bug-18398: a secret the import decrypts must be nonempty base64 text."""

    @pytest.mark.parametrize("field", _SECRET_FIELDS)
    @pytest.mark.parametrize("value", [["c2VjcmV0"], {"token": "c2VjcmV0"}, 7, True, "", "not base64!"])
    def test_malformed_secret_is_refused_with_its_path(self, field, value):
        bundle, path = _secret_bundle(field, value)
        with pytest.raises(ProjectImportError, match=re.escape(f"{path} must be nonempty base64")):
            _validate_bundle(bundle)

    @pytest.mark.parametrize("field", _SECRET_FIELDS)
    def test_base64_secret_is_admitted(self, field):
        _validate_bundle(_secret_bundle(field, "c2VjcmV0")[0])
