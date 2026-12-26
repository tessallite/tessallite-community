---
title: "Model Translations"
audience: modeller
area: modelling
updated: 2026-12-23
---

## What this covers

A model has names, descriptions and glossary terms. With translations, each reader can see them in their own language. A reader in Paris sees "Chiffre d'affaires" where a reader in London sees "Revenue". Both use the same measure and get the same numbers.

You need to be a modeller of the model.

---

## Open the Translations screen

1. Open the model in the **Model Builder**.
2. In the toolbar on the left, open **Governance** and choose **Translations**.
3. Choose a **Language**. The line beside it says how many texts are done, for example "12 of 40 texts translated".

The table shows every text that can be translated. The original is on the left and the translation is on the right.

| Kind | Texts |
|---|---|
| Dimension | Name, description |
| Measure | Name, description |
| Glossary | Term, definition |
| Model | Name, description |

Use **Kind**, **Status** and **Search** to find a text. A text has one of these statuses:

- **Missing**: nobody has translated it yet.
- **AI draft**: AI wrote it and nobody has accepted it.
- **Done**: a person wrote it, accepted it or imported it.

---

## Translate by hand

1. Type the translation beside the original text. Arabic is written from right to left.
2. Repeat this for as many texts as you like.
3. Select **Save changes**.

To remove a translation, select the cross at the end of its row. Readers then see the original text.

---

## Let AI write the first draft

1. Choose the language. Use **Kind** or **Search** if you want only some of the texts.
2. Select **Draft missing with AI**. Texts that already have a translation stay as they are.
3. Read each draft and correct it where needed.
4. Select the tick at the end of the row to accept one draft, or **Accept shown AI drafts** to accept all drafts on the page.

**Example.** AI drafts "Revenu" for the measure "Revenue". Your company says "Chiffre d'affaires". Type the right words and select the tick.

You can select **Stop** while AI is working. The drafts that are ready stay. AI drafts use the same AI provider as the business glossary. The names and descriptions are sent to that provider.

---

## Show the translations to readers

Readers see translations after you **deploy** the model. They never see an AI draft that nobody has accepted.

A reader chooses a language with the language button at the top of the screen. Translations then appear in:

- the names of measures and dimensions in the pivot, and the information window of a measure;
- the terms and definitions in the **Glossary** panel;
- the [public glossary](business-glossary.md), where the reader can also choose the language on the page. Its downloads use the same language.

A text without a translation is shown in its original language, so you can deploy before everything is done.

---

## Work with a translator

1. Choose the language and select **Export CSV** or **Export JSON**.
2. Ask the translator to change the text in the `translated_text` column.
3. Select **Import CSV or JSON** and choose the file.

The file holds the texts that already have a translation. To send all texts to a translator, let AI draft the missing ones first.

Each row needs `entity_type`, `entity_id`, `field_name`, `locale` and `translated_text`. The `source` column says who wrote the text. Rows with the source `llm` stay AI drafts. Change it to `user` when the translator has checked them. The screen tells you which rows were skipped and why.

---

## Use the API

All addresses start with `/api/v1/projects/{project_id}/models/{model_id}/translations`.

| Request | Use |
|---|---|
| `GET /sources` | List every text that can be translated |
| `GET ?locale=fr` | List the translations of one language |
| `POST` | Save one translation |
| `POST /bulk` | Save many: `{"translations": [...]}` |
| `DELETE /{id}` | Remove one translation |
| `GET /export?format=csv&locale=fr` | Download |
| `POST /import` | Upload a CSV file or a JSON array as `file` |
| `GET /coverage` | Count the translated texts of each language |
| `POST /bootstrap` | Draft missing texts with AI: `{"target_locale": "fr"}` |

One translation looks like this:

```json
{
  "entity_type": "dimension",
  "entity_id": "id-of-the-dimension",
  "field_name": "display_name",
  "locale": "fr",
  "translated_text": "Catégorie de produit"
}
```

`entity_type` is `dimension`, `measure`, `glossary_entry` or `model`. `field_name` is `display_name` or `description`, and for a glossary entry `term` or `definition`. The languages are `ar`, `de`, `es`, `fr`, `ja`, `pt` and `zh`.

An upload can hold 1,000 rows. An administrator can change this with `TRANSLATION_IMPORT_MAX_ROWS` in the model service.

---

## Limitations

- Translations change words only. Numbers, formulas, access rules and the names used in queries stay the same.
- Excel, Power BI, SQL tools and the chat agent show the original names.
- Hierarchies, levels, KPIs, folders and the values inside a dimension cannot be translated.
- When you change the text of a glossary entry, the translation of that text is removed and becomes **Missing** again. When you rename a dimension, a measure or the model, its translation stays. Check it yourself.
- The model name and description are translated in the public glossary only. No screen shows a translated dimension description yet.
- Changes that are not saved are lost when you close the screen.

---

## Related

- [Business Glossary](business-glossary.md)
- [Define Dimensions](define-dimensions.md)
- [Define Measures](define-measures.md)

---

<- [Model Templates](model-templates.md) | [Home](../index.md) | [Model Details ->](model-details.md)
