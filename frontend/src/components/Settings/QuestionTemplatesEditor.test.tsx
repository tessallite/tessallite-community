import { useState } from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ConfirmProvider } from "../Confirm";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import QuestionTemplatesEditor from "./QuestionTemplatesEditor";
import { listTemplates } from "./questionTemplates";
import type { ShapeDocument } from "./shapesForm";

const template = (id: string, extra: Record<string, unknown> = {}) => ({
  id, recipe_kind: "query", description: `Type ${id}`, examples: ["q"], required_slots: ["measure"],
  compatible_tools: ["query"], required_evidence: ["x"], ...extra,
});
const doc = (entries: unknown[] | null): ShapeDocument =>
  ({ version: 1, families: {}, ...(entries ? { question_patterns: { version: 1, entries } } : {}) }) as unknown as ShapeDocument;

function Harness({ start, builtin, disabled = false, seen }: {
  start: ShapeDocument; builtin: ShapeDocument | null; disabled?: boolean; seen: ShapeDocument[];
}) {
  const [current, setCurrent] = useState(start);
  return (
    <I18nContext.Provider value={en as Record<string, string>}>
      <ConfirmProvider>
        <QuestionTemplatesEditor
          doc={current} builtin={builtin} disabled={disabled}
          onChange={(next) => { seen.push(next); setCurrent(next); }}
        />
      </ConfirmProvider>
    </I18nContext.Provider>
  );
}

describe("question templates editor", () => {
  it("edits how the narrator presents a template and adds a new template", () => {
    const seen: ShapeDocument[] = [];
    render(<Harness start={doc([template("composition_share")])} builtin={null} seen={seen} />);

    fireEvent.change(screen.getByLabelText("How to present the answer (narrator)"), {
      target: { value: "State each part's share first." },
    });
    expect(listTemplates(seen.at(-1)!)[0].narration_instructions).toBe("State each part's share first.");

    fireEvent.change(screen.getByLabelText("New template id"), { target: { value: "margin_by_region" } });
    fireEvent.click(screen.getByRole("button", { name: "Add template" }));
    const ids = listTemplates(seen.at(-1)!).map((item) => item.id);
    expect(ids).toEqual(["composition_share", "margin_by_region"]);
  });

  it("maps the chosen answer route to the matching tool", () => {
    const seen: ShapeDocument[] = [];
    render(<Harness start={doc([template("definition_metadata")])} builtin={null} seen={seen} />);
    fireEvent.mouseDown(screen.getByLabelText("Answered by"));
    fireEvent.click(screen.getByRole("option", { name: "Model definition" }));
    const edited = listTemplates(seen.at(-1)!)[0];
    expect(edited.recipe_kind).toBe("definition");
    expect(edited.compatible_tools).toEqual(["describe_model"]);
  });

  it("shows the built-in templates for a registry saved before templates existed", () => {
    const seen: ShapeDocument[] = [];
    render(<Harness start={doc(null)} builtin={doc([template("ranking"), template("funnel")])} seen={seen} />);
    fireEvent.change(screen.getByLabelText("Question type"), { target: { value: "Top entities" } });
    // The first edit copies the built-in set, so no template is lost.
    expect(listTemplates(seen.at(-1)!).map((item) => item.id)).toEqual(["ranking", "funnel"]);
  });

  it("is read-only while the built-in registry is in use", () => {
    render(<Harness start={doc([template("ranking")])} builtin={null} disabled seen={[]} />);
    expect(screen.getByLabelText("Question type")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Add template" })).not.toBeInTheDocument();
  });

  it("Bug-10505: keeps spaces, new lines and commas while typing and stores the trimmed lists", () => {
    const seen: ShapeDocument[] = [];
    render(<Harness start={doc([template("ranking")])} builtin={null} seen={seen} />);
    const examples = screen.getByLabelText("Example questions") as HTMLTextAreaElement;

    fireEvent.change(examples, { target: { value: "q\ntop " } });
    expect(examples.value).toBe("q\ntop ");
    fireEvent.change(examples, { target: { value: "q\ntop 5 customers\n" } });
    expect(examples.value).toBe("q\ntop 5 customers\n");
    expect(listTemplates(seen.at(-1)!)[0].examples).toEqual(["q", "top 5 customers"]);

    const slots = screen.getByLabelText("Parts of the question") as HTMLInputElement;
    fireEvent.change(slots, { target: { value: "measure, " } });
    expect(slots.value).toBe("measure, ");
    fireEvent.change(slots, { target: { value: "measure, top n" } });
    expect(listTemplates(seen.at(-1)!)[0].required_slots).toEqual(["measure", "top n"]);

    fireEvent.blur(examples);
    expect(examples.value).toBe("q\ntop 5 customers");
  });
});
