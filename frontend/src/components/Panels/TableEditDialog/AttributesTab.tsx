import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Divider,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import EditIcon from "@mui/icons-material/Edit";
import DeleteIcon from "@mui/icons-material/Delete";
import ScienceIcon from "@mui/icons-material/Science";
import { tableAttributesApi, userDefinedAttributesApi } from "../../../api/client";
import { useDataTags, useTargetAvailability } from "../../../api/hooks";
import { useCanAuthorModel } from "../../../auth/useCanAuthorModel";
import type {
  ModelTable,
  TableAttribute,
  UserDefinedAttribute,
  UserDefinedAttributeCreate,
  UserDefinedAttributeUpdate,
  UserDefinedAttributeValidateRequest,
} from "../../../api/types";
import SyncColumnsButton from "./SyncColumnsButton";
import { classifyUserDefinedAttribute, type AttributeRole } from "./classifyAttribute";
import { useT } from "../../../i18n";
import { recordCreate, recordDelete, recordUpdate } from "../../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../../Builder/useHistoryVisit";

type OutputType = "varchar" | "integer" | "numeric" | "date";

interface Props {
  projectId: string;
  modelId: string;
  table: ModelTable;
  connectionId: string | null;
}

export default function AttributesTab({ projectId, modelId, table, connectionId }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const canEdit = useCanAuthorModel();

  const attributes = useQuery({
    queryKey: ["tableAttributes", projectId, modelId, table.id],
    queryFn: () => tableAttributesApi.list(projectId, modelId, table.id),
    staleTime: 20 * 1000,
  });

  const udaList = useQuery({
    queryKey: ["userDefinedAttributes", projectId, modelId, table.id],
    queryFn: () => userDefinedAttributesApi.list(projectId, modelId, table.id),
    staleTime: 20 * 1000,
    enabled: canEdit,
  });

  const functionCatalog = useQuery({
    queryKey: ["userDefinedAttributeFunctionCatalog", projectId, modelId, table.id, connectionId],
    queryFn: () => userDefinedAttributesApi.functionCatalog(projectId, modelId, table.id),
    staleTime: 0,
    enabled: canEdit,
  });
  const availableFunctions = functionCatalog.isFetching || functionCatalog.isError ? [] : functionCatalog.data ?? [];

  // F-008-08: tagged columns show their data-tag chips next to the name,
  // as documented in the Data Tags help page.
  const dataTags = useDataTags(projectId, modelId);
  const tagNamesByColumnId = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const tag of dataTags.data ?? []) {
      for (const c of tag.columns) {
        const list = map.get(c.column_id) ?? [];
        list.push(tag.tag_name);
        map.set(c.column_id, list);
      }
    }
    return map;
  }, [dataTags.data]);

  const [editingAttrId, setEditingAttrId] = useState<string | null>(null);
  const [editingIsGenerated, setEditingIsGenerated] = useState(false);
  const [name, setName] = useState("");
  const [expression, setExpression] = useState("");
  const [outputType, setOutputType] = useState<OutputType>("varchar");
  const [description, setDescription] = useState("");
  // Bug-10642: a new calculated field is classified in the same step (the
  // Classification tab's own request), so it is usable as soon as it exists.
  const [useAs, setUseAs] = useState<AttributeRole | "none">("dimension");
  const [selectedFunction, setSelectedFunction] = useState("");
  const functionToInsert = availableFunctions.find((option) => option.name === selectedFunction);
  const [localError, setLocalError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TableAttribute | null>(null);

  const invalidateAttrs = () => {
    qc.invalidateQueries({ queryKey: ["tableAttributes", projectId, modelId, table.id] });
    qc.invalidateQueries({ queryKey: ["userDefinedAttributes", projectId, modelId, table.id] });
    qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
  };

  const validateFormula = useMutation({
    mutationFn: (data: UserDefinedAttributeValidateRequest) => {
      availability.assertAvailable("user_defined_attribute", undefined);
      return userDefinedAttributesApi.validate(projectId, modelId, table.id, data);
    },
  });
  const preview = validateFormula.data;
  const previewPassed = Boolean(
    preview?.parse_valid && preview.columns_resolved && preview.live_validation.success,
  );

  const createUda = useMutation({
    mutationFn: async (data: UserDefinedAttributeCreate) => {
      availability.assertAvailable("user_defined_attribute", undefined);
      const contextKey = availability.contextKey;
      const created = await userDefinedAttributesApi.create(projectId, modelId, table.id, data);
      let classifyError: string | null = null;
      if (useAs !== "none") {
        try {
          availability.assertCurrent(contextKey);
          await classifyUserDefinedAttribute(projectId, modelId, created, useAs);
        } catch (err) {
          const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
          classifyError = typeof detail === "string" ? detail : t("tableEditAttrs.classifyFailed");
        }
      }
      return { created, classifyError };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ created, classifyError }, data, visit) => {
      recordCreate(visit, "userDefinedAttribute", created.id, {
        ...data,
        __table_id: table.id,
      });
      invalidateAttrs();
      clearForm();
      if (classifyError) setLocalError(classifyError);
    },
    onError: (err: { response?: { data?: { detail?: string } } }) => {
      setLocalError(err?.response?.data?.detail ?? t("tableEditAttrs.createAttrFailed"));
    },
  });

  const updateUda = useMutation({
    mutationFn: ({ id, data, prior, revalidate }: {
      id: string;
      data: UserDefinedAttributeUpdate;
      prior: Record<string, unknown>;
      revalidate: boolean;
    }) => {
      availability.assertAvailable("user_defined_attribute", id);
      if (availability.scoped && (revalidate || data.expression !== prior.expression || data.output_data_type !== prior.output_data_type))
        availability.assertAvailable("user_defined_attribute", undefined);
      return userDefinedAttributesApi.update(projectId, modelId, table.id, id, revalidate ? { ...data, revalidate } : data);
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (_updated, variables, visit) => {
      recordUpdate(
        visit,
        "userDefinedAttribute",
        variables.id,
        variables.prior,
        { ...variables.data, __table_id: table.id },
      );
      invalidateAttrs();
      clearForm();
    },
    onError: (err: { response?: { data?: { detail?: string } } }) => {
      setLocalError(err?.response?.data?.detail ?? t("tableEditAttrs.updateAttrFailed"));
    },
  });

  const deleteAttribute = useMutation({
    mutationFn: ({ attr }: { attr: TableAttribute }) => {
      availability.assertAvailable(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id);
      return tableAttributesApi.delete(
        projectId,
        modelId,
        table.id,
        attr.id,
        attr.is_user_defined ? "user_defined" : "physical",
      );
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (_deleted, variables, visit) => {
      if (variables.attr.is_user_defined) {
        const prior = udaList.data?.find((uda) => uda.id === variables.attr.id);
        if (prior) {
          recordDelete(visit, "userDefinedAttribute", prior.id, {
            name: prior.name,
            expression: prior.expression,
            output_data_type: prior.output_data_type,
            description: prior.description ?? undefined,
            __table_id: table.id,
          });
        }
      }
      invalidateAttrs();
    },
    onError: (err: { response?: { data?: { detail?: string } } }) => {
      setLocalError(err?.response?.data?.detail ?? t("tableEditAttrs.removeAttrFailed"));
    },
  });

  function clearForm() {
    setEditingAttrId(null);
    setEditingIsGenerated(false);
    setName("");
    setExpression("");
    setOutputType("varchar");
    setDescription("");
    setUseAs("dimension");
    setSelectedFunction("");
    validateFormula.reset();
    setLocalError(null);
  }

  function insertFunctionTemplate() {
    if (!functionToInsert) return;
    setExpression((prev) => (prev.trim() ? `${prev}\n${functionToInsert.template}` : functionToInsert.template));
    validateFormula.reset();
    setLocalError(null);
  }

  function startEdit(attrId: string) {
    if (!availability.allows("user_defined_attribute", attrId)) return;
    const uda = udaList.data?.find((a: UserDefinedAttribute) => a.id === attrId);
    if (!uda) {
      setLocalError(t("tableEditAttrs.loadAttrError"));
      return;
    }
    setEditingAttrId(attrId);
    setEditingIsGenerated(Boolean(uda.is_generated));
    setName(uda.name);
    setExpression(uda.expression);
    setOutputType(uda.output_data_type);
    setDescription(uda.description ?? "");
    validateFormula.reset();
    setLocalError(null);
  }

  function onSubmit() {
    if (!name || !expression) {
      setLocalError(t("tableEditAttrs.nameExpressionRequired"));
      return;
    }
    const data = {
      name,
      expression,
      output_data_type: outputType,
      description: description || undefined,
    } satisfies UserDefinedAttributeCreate;
    if (editingAttrId) {
      const prior = udaList.data?.find((uda) => uda.id === editingAttrId);
      updateUda.mutate({
        id: editingAttrId,
        data,
        revalidate: prior?.validated === false && previewPassed
          && validateFormula.variables?.expression === expression
          && validateFormula.variables?.output_data_type === outputType,
        prior: prior
          ? {
              name: prior.name,
              expression: prior.expression,
              output_data_type: prior.output_data_type,
              description: prior.description ?? undefined,
              __table_id: table.id,
            }
          : { __table_id: table.id },
      });
    } else {
      createUda.mutate(data);
    }
  }

  const physicalCount = (attributes.data ?? []).filter((a) => !a.is_user_defined).length;
  const udaCount = (attributes.data ?? []).filter((a) => a.is_user_defined).length;

  return (
    <Stack spacing={2} sx={{ mt: 1 }}>
      {localError && (
        <Alert severity="error" onClose={() => setLocalError(null)}>{localError}</Alert>
      )}
      {previewPassed && !localError && (
        <Alert severity="success">
          {t("tableEditAttrs.validationPassed")}
        </Alert>
      )}
      {((preview && !previewPassed) || validateFormula.isError) && (
        <Alert severity="error" onClose={() => validateFormula.reset()}>
          {preview?.live_validation.error ?? t("tableEditAttrs.validationFailed")}
        </Alert>
      )}

      {physicalCount === 0 && (
        <Alert
          severity="info"
          action={canEdit && (
            <SyncColumnsButton
              projectId={projectId}
              modelId={modelId}
              table={table}
              connectionId={connectionId}
              variant="text"
              label={t("tableEditAttrs.syncColumnsLabel")}
            />
          )}
        >
          {t("tableEditAttrs.noPhysicalColumnsAlert")}
        </Alert>
      )}

      {/* Existing attributes list */}
      <Box>
        <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
          {t("tableEditAttrs.existingAttrsTitle")}
          {udaCount > 0 && (
            <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 1 }}>
              {t("tableEditAttrs.computedCount", {
                computed: String(udaCount),
                physical: String(physicalCount),
              })}
            </Typography>
          )}
        </Typography>

        <TableContainer
          sx={{ border: 1, borderColor: "divider", borderRadius: 1, maxHeight: 180 }}
        >
          <Table size="small" stickyHeader>
            <TableHead>
              <TableRow>
                <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50" }}>
                  {t("tableEditAttrs.nameHeader")}
                </TableCell>
                <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50" }}>
                  {t("tableEditAttrs.expressionHeader")}
                </TableCell>
                <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 80 }}>
                  {t("tableEditAttrs.kindHeader")}
                </TableCell>
                <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 80, textAlign: "right" }}>
                  {t("tableEditAttrs.actionsHeader")}
                </TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {(attributes.data ?? []).length === 0 && (
                <TableRow>
                  <TableCell colSpan={4} sx={{ color: "text.secondary", py: 2 }}>
                    {t("tableEditAttrs.noAttributes")}
                  </TableCell>
                </TableRow>
              )}
              {attributes.data?.map((attr) => (
                <TableRow key={attr.id} hover aria-disabled={!availability.allows(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id)}
                  title={availability.reason(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id)}
                  sx={{ opacity: availability.allows(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id) ? 1 : 0.45, filter: availability.allows(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id) ? undefined : "grayscale(1)" }}>
                  <TableCell sx={{ py: 0.5 }}>
                    <Typography
                      component="div"
                      variant="body2"
                      sx={{
                        fontFamily: attr.is_user_defined ? "monospace" : "inherit",
                        fontStyle: attr.is_user_defined ? "italic" : "normal",
                        fontSize: "0.8rem",
                        color: attr.is_user_defined ? "secondary.main" : "text.primary",
                      }}
                    >
                      {attr.is_user_defined ? t("attributes.computedPrefix") : ""}{attr.name}
                      {(tagNamesByColumnId.get(attr.id) ?? []).map((tagName) => (
                        <Tooltip key={tagName} title={t("tableEditAttrs.dataTagTooltip")}>
                          <Chip
                            label={tagName}
                            size="small"
                            variant="outlined"
                            sx={{ ml: 0.5, height: 18, fontSize: "0.65rem" }}
                          />
                        </Tooltip>
                      ))}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ py: 0.5 }}>
                    {attr.expression ? (
                      <Typography
                        variant="caption"
                        sx={{ fontFamily: "monospace", color: "text.secondary" }}
                      >
                        {attr.expression}
                      </Typography>
                    ) : (
                      <Typography variant="caption" color="text.disabled">
                        {t("common.na")}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell
                    sx={{
                      fontSize: "0.75rem",
                      color: attr.is_user_defined ? "secondary.main" : "text.secondary",
                      py: 0.5,
                    }}
                  >
                    {attr.is_user_defined ? t("tableEditAttrs.kindComputed") : t("tableEditAttrs.kindPhysical")}
                  </TableCell>
                  <TableCell sx={{ textAlign: "right", py: 0.5 }}>
                    {canEdit && attr.is_user_defined && (
                      <Tooltip title={t("tableEditAttrs.editFormulaTooltip")}>
                        <IconButton size="small" disabled={!availability.allows("user_defined_attribute", attr.id)} onClick={() => startEdit(attr.id)}>
                          <EditIcon sx={{ fontSize: 16 }} />
                        </IconButton>
                      </Tooltip>
                    )}
                    {canEdit && <Tooltip title={t("tableEditAttrs.removeTooltip")}>
                      <IconButton
                        size="small"
                        onClick={() => setDeleteTarget(attr)}
                        disabled={deleteAttribute.isPending || !availability.allows(attr.kind === "user_defined" ? "user_defined_attribute" : "column", attr.id)}
                      >
                        <DeleteIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </Tooltip>}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      </Box>

      {canEdit && <Divider />}

      {/* Add / edit form */}
      {canEdit && <Box>
        <Typography variant="subtitle2" sx={{ mb: 1 }}>
          {editingAttrId ? t("tableEditAttrs.editComputedTitle") : t("tableEditAttrs.addComputedTitle")}
        </Typography>

        <Stack spacing={1.5}>
          <TextField
            label={t("tableEditAttrs.nameLabel")}
            value={name}
            onChange={(e) => setName(e.target.value)}
            fullWidth
            size="small"
          />
          <TextField
            label={t("tableEditAttrs.expressionLabel")}
            value={expression}
            onChange={(e) => {
              setExpression(e.target.value);
              validateFormula.reset();
            }}
            fullWidth
            multiline
            minRows={3}
            size="small"
            placeholder={t("tableEditAttrs.expressionPlaceholder")}
            disabled={editingIsGenerated || availability.scoped}
            helperText={availability.scoped ? t("workingTarget.draft") : editingIsGenerated ? t("tableEditAttrs.generatedExpressionHint") : undefined}
          />
          {!editingIsGenerated && (
            <Box sx={{ display: "flex", gap: 1 }}>
              <FormControl size="small" fullWidth>
                <InputLabel>{t("tableEditAttrs.functionLabel")}</InputLabel>
                <Select inputProps={{ "aria-label": t("tableEditAttrs.functionLabel") }}
                  value={functionToInsert?.name ?? ""}
                  label={t("tableEditAttrs.functionLabel")}
                  disabled={availableFunctions.length === 0}
                  onChange={(e) => setSelectedFunction(String(e.target.value))}
                >
                  {availableFunctions.map((fn) => (
                    <MenuItem key={fn.name} value={fn.name}>
                      {fn.name}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
              <Button variant="outlined" onClick={insertFunctionTemplate} disabled={availability.scoped || !functionToInsert}>
                {t("tableEditAttrs.insertButton")}
              </Button>
            </Box>
          )}
          {!editingIsGenerated && functionToInsert && (
            <Typography variant="caption" color="text.secondary">
              {functionToInsert.signature}
              {t("attributes.signatureSeparator")}
              {functionToInsert.description}
            </Typography>
          )}
          <Box sx={{ display: "flex", gap: 1 }}>
            <FormControl size="small" sx={{ minWidth: 140 }}>
              <InputLabel>{t("tableEditAttrs.outputTypeLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("tableEditAttrs.outputTypeLabel") }}
                disabled={availability.scoped}
                value={outputType}
                label={t("tableEditAttrs.outputTypeLabel")}
                onChange={(e) => {
                  setOutputType(e.target.value as OutputType);
                  validateFormula.reset();
                }}
              >
                <MenuItem value="varchar">{t("attributes.typeVarchar")}</MenuItem>
                <MenuItem value="integer">{t("attributes.typeInteger")}</MenuItem>
                <MenuItem value="numeric">{t("attributes.typeNumeric")}</MenuItem>
                <MenuItem value="date">{t("attributes.typeDate")}</MenuItem>
              </Select>
            </FormControl>
            <TextField
              label={t("tableEditAttrs.descriptionLabel")}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              fullWidth
              size="small"
              placeholder={t("tableEditAttrs.descriptionPlaceholder")}
            />
          </Box>

          {!editingAttrId && (
            <FormControl size="small" sx={{ maxWidth: 260 }}>
              <InputLabel>{t("tableEditAttrs.useAsLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("tableEditAttrs.useAsLabel") }}
                disabled={availability.scoped}
                value={useAs}
                label={t("tableEditAttrs.useAsLabel")}
                onChange={(e) => setUseAs(e.target.value as AttributeRole | "none")}
                data-testid="uda-use-as"
              >
                <MenuItem value="dimension">{t("columnRole.dimension")}</MenuItem>
                <MenuItem value="date_key">{t("columnRole.dateKey")}</MenuItem>
                <MenuItem value="measure">{t("columnRole.measure")}</MenuItem>
                <MenuItem value="none">{t("tableEditAttrs.useAsLater")}</MenuItem>
              </Select>
            </FormControl>
          )}

          <Box display="flex" justifyContent="flex-end" gap={1}>
            {editingAttrId && (
              <Button onClick={clearForm} size="small">
                {t("common.cancel")}
              </Button>
            )}
            <Button
              startIcon={<ScienceIcon sx={{ fontSize: 16 }} />}
              onClick={() => {
                setLocalError(null);
                validateFormula.mutate({ expression, output_data_type: outputType });
              }}
              disabled={availability.scoped || !expression || validateFormula.isPending || updateUda.isPending}
              size="small"
            >
              {validateFormula.isPending ? <CircularProgress size={14} /> : t("tableEditAttrs.validateButton")}
            </Button>
            <Button
              variant="contained"
              onClick={onSubmit}
              disabled={!availability.allows("user_defined_attribute", editingAttrId) || createUda.isPending || updateUda.isPending || validateFormula.isPending}
              size="small"
            >
              {editingAttrId ? t("tableEditAttrs.updateButton") : t("tableEditAttrs.addButton")}
            </Button>
          </Box>
        </Stack>
      </Box>}

      <Dialog open={canEdit && deleteTarget !== null} onClose={() => setDeleteTarget(null)}>
        <DialogTitle>{t("tableEditAttrs.removeDialogTitle")}</DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t("tableEditAttrs.removeDialogMessage", { name: deleteTarget?.name ?? "" })}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDeleteTarget(null)} size="small">
            {t("common.cancel")}
          </Button>
          <Button
            variant="contained"
            size="small"
            disabled={deleteAttribute.isPending || !deleteTarget || !availability.allows(deleteTarget.kind === "user_defined" ? "user_defined_attribute" : "column", deleteTarget.id)}
            onClick={() => {
              if (deleteTarget) {
                deleteAttribute.mutate({ attr: deleteTarget });
                setDeleteTarget(null);
              }
            }}
          >
            {deleteAttribute.isPending ? <CircularProgress size={14} /> : t("tableEditAttrs.removeButton")}
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}
