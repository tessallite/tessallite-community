---
title: "Step-by-step Excel Add-in Scenarios"
audience: end user
area: analyst-guides
updated: 2026-10-10
---

## What this covers

This page teaches the Tessallite Excel add-in one small lesson at a time. The add-in is a panel that opens inside Excel, on the right side of the sheet. With it you can put Tessallite numbers into cells with formulas, build tables and PivotTables by picking fields, look at KPIs, ask questions in plain words, and see the rows behind a number.

Each lesson tells you what you will learn, why it is useful, the idea behind it, the steps, what you should see, and how to fix common mistakes.

The lessons about formulas and about the local PivotTable follow automated tests that run in real Excel. The other lessons follow the add-in itself and its main help page, [Tessallite Excel Add-in](../integrations/excel-add-in.md).

If you want lessons about ordinary Excel PivotTables connected to Tessallite, read [Step-by-step Excel Scenarios](excel-scenarios-step-by-step.md). The two pages go together.

---

## Words used on this page

| Word | What it means |
|---|---|
| Add-in | A small program that adds new buttons and a new panel to Excel. |
| Task pane | The panel the add-in opens on the right side of the Excel window. This page calls it "the pane". |
| Model | A set of business numbers and fields that someone prepared and published in Tessallite. The lessons use the model `modely`. |
| Measure | A number you can total or average, such as **base amount**. |
| Field | A way to group or filter a number, such as **country code** or **account type**. Tessallite also calls it a dimension. |
| KPI | A measure with a goal and a status. The status says if the number is good, in the middle, or poor. |
| Persona | The view of the model made for one group of people. It decides which measures, fields and rows you can see. |
| Tenant | The name of your organisation in Tessallite, for example `my-workspace`. |
| Custom function | A formula that an add-in gives to Excel. All Tessallite custom functions start with `TESSALLITE.` |
| Named list | A list of members that a modeller saved under a name, such as the top five countries. |
| Refresh | Asking Tessallite for the numbers again, so the sheet shows the newest ones. |

---

## The model used in the lessons

The lessons use the same model as the PivotTable lessons: `modely`, in the project `project1`. It holds payment transactions.

| Name you type in a formula | Name you see in lists | What it is |
|---|---|---|
| `base_amount` | base amount | A measure: the amount of the transactions, added up. |
| `transaction_count` | transaction count | A measure: how many transactions there are. |
| `card_entry_mode_name` | card entry mode name | A field: how the card was read, for example `Chip`. |
| `account_type` | account type | A field: the kind of account. |
| `Average Transaction Value` | Average Transaction Value | A KPI with a goal and a status. |

In a formula you type the technical name, with underscores, exactly as the pane's measure list shows it. In a table on the sheet you see the friendly name.

---

## The lessons

| Part | Lessons |
|---|---|
| Getting ready | 1 to 4 |
| Formulas in cells | 5 to 11 |
| The pane: tables, PivotTables and KPIs | 12 to 17 |
| The pane: questions, detail rows, personas and refresh | 18 to 21 |
| Messages | 22 |
| A model change while a formula is waiting | 23 |

Lessons 12 to 21 are about the pane. They share one picture of the pane. It is in lesson 3.

---

## 1. Get the add-in into Excel

**What you will learn.** How the add-in gets into your Excel, and how to add it to a workbook.

**Why it is useful.** Nothing else on this page works until Excel knows the add-in.

**The idea.** The add-in is not a file you install like a game. It is a web page that Excel opens inside the pane. A small file called a manifest tells Excel where that web page lives. Your administrator puts the manifest in a shared folder, and Excel is told to trust that folder. Excel only opens the page over a safe connection (`https`), so your PC must also trust the certificate of the Tessallite server. A certificate is the server's proof of who it is.

**Before you start.** Ask your administrator for the address of the shared folder. The add-in works with Excel for Windows from Microsoft 365, with a one-time purchase of Excel 2019 (such as Home and Student) or 2021, version 2002 or later, and with volume-licensed Excel 2021 or later. A volume-licensed Excel 2019 and Excel on iPad cannot load it. Close Excel.

**Steps**

1. Open the shared folder your administrator gave you.
2. Double-click **1-setup-this-pc.cmd**. Do not choose "Run as administrator".
3. If your administrator uses a local certificate authority and Windows asks for permission, click **Yes**. Publicly trusted servers skip certificate installation.
4. Wait until the window says **Setup done**. Press a key to close it.
5. Start Excel and open a blank workbook.
6. Click **Home**, then **Add-ins**, then **More Add-ins**.
7. Click the **SHARED FOLDER** tab.
8. Click **Tessallite**, then click **Add**.

**What you should see.** A **Tessallite** button on the ribbon, usually on the **Home** tab. When you click it, the pane opens on the right.

**If it does not look right.** If the window says **SETUP NOT COMPLETE**, read the step marked **FAILED**, fix it and run the file again. If the **SHARED FOLDER** tab is empty, close Excel completely and start it again; Excel reads the trusted folder only when it starts. If you cannot open the shared folder at all, ask your administrator for access to it. If the message says that Excel can show only one shared folder, your PC already uses the folder of another add-in. Example: Excel already shows the folder of a mapping add-in. The setup leaves that folder alone and tells you two ways to go on. The easier one: your administrator copies the Tessallite manifest into the folder Excel already shows.

**Good to know.** You do steps 1 to 4 once for each PC. You do steps 5 to 8 once; after that Excel remembers the add-in. Your administrator can also give you the manifest as a file: then click **Insert**, **Get Add-ins**, **My Add-ins**, **Upload My Add-in** and pick the file.

---

## 2. Open the pane and sign in

**What you will learn.** How to open the Tessallite pane and sign in.

**Why it is useful.** Tessallite must know who you are before it shows any number. What you may see depends on you.

**The idea.** While the pane is open, the add-in renews your session for up to eight hours if you used the pane or changed the worksheet selection in the previous 15 minutes. Sign in again if your session expires or your directory cannot confirm an enabled account and unchanged groups.

**Before you start.** Finish lesson 1. Have your tenant name, email and password or personal access token ready.

**Steps**

1. Click the **Tessallite** button on the ribbon. The pane opens.
2. Look at **Server URL**. It is usually filled in already with the address of your Tessallite server. If it is empty, type the address. It starts with `https://`.
3. In **Tenant**, type your tenant name, for example `my-workspace`.
4. In **Email**, type your email address.
5. In **Password**, type your password. If you use single sign-on (SSO), create a personal access token in Tessallite on the web and paste it here.
6. Select **Remember this profile** on your own computer to fill in the server, tenant and email next time. Switching profiles fills in the selected connection. Enter the password or token each time you sign in.
7. Click **Connect**.

**What you should see.** The sign-in form goes away. The pane shows three tabs: **Analyse**, **KPIs** and **Ask**. The bottom of the pane shows that you are connected, and your persona.

**If it does not look right.** If you see **Login failed**, check the three boxes again. The tenant name must be typed exactly. If the box under **Server URL** says **Must start with https:// or http://**, add `https://` in front of the address. Do not try many times in a row: after five wrong passwords the account is locked for fifteen minutes.

**Good to know.** The gear menu at the top of the pane holds your saved profiles, **Diagnostics** and **Sign Out**. Sign out on a PC that other people use.

---

## 3. Pick the project, the model and the persona

**What you will learn.** How to tell the add-in which model you want to work with.

**Why it is useful.** Every formula and every table reads from the model that is selected in the pane.

**The idea.** A tenant can hold several projects, and a project can hold several models. The pane works with one model at a time. The persona is the view of that model made for you.

**Before you start.** Be signed in (lesson 2).

**Steps**

1. Click the project and model title at the top of the pane.
2. Choose the project `project1`.
3. Choose the model `modely`.
4. If you have more than one persona, choose the one you want.

**What you should see.** The title at the top of the pane names the project and the model. On the **Analyse** tab, the sections **Measures**, **KPIs**, **Named lists**, **Dimensions** and **Hierarchies** fill in, each with a count. They show only what your persona is allowed to see.

![The Tessallite pane on the right side of Excel: the title Project 1 / modely at the top, the tabs Analyse, KPIs and Ask, the four zones Values, Rows, Columns and Filters, a toolbar with the Live tick box, and the sections Measures, KPIs, Named lists, Dimensions and Hierarchies. The bottom line says Connected and names the persona.](../assets/screencaps/excel-addin-lesson-pane.png)

**If it does not look right.** If the pane says **the published version of this model is unavailable**, the model was not published properly. Ask your modeller to deploy it again, then open the pane again. If a measure you expect is not in the list, your persona does not include it; ask your administrator.

**Good to know.** The add-in always shows the published model. A change that a modeller has not deployed yet does not appear in Excel.

---

## 4. Check that the add-in is healthy

**What you will learn.** How to ask the add-in for a short report about itself.

**Why it is useful.** It is the quickest way to find out why a formula does not work, and it is the text to send to support.

**The idea.** `TESSALLITE.DIAG` is a formula that returns a line of text, not a number. Each part of the line is one check.

**Before you start.** Be signed in with `modely` selected (lesson 3).

**Steps**

1. Click cell `A1`.
2. Type `=TESSALLITE.DIAG()` and press **Enter**.

**What you should see.** One line of text made of short parts. `STOR=OK` means the add-in can read its saved sign-in. `BATCH=YES` means it can read all saved values in one go. `CTX=OK` means it could read which model is selected. `SLUG=modely` and `MNAME=modely` are the technical name and the shown name of the selected model. `URL=OK` means it knows the server. `FETCH=200` means the server answered.

![Cell A1 holds the formula =TESSALLITE.DIAG() and shows the line STOR=OK, BATCH=YES, CTX=OK, SLUG=modely, MNAME=modely, URL=OK, FETCH=200. Cell A2 shows the formula as text.](../assets/screencaps/excel-addin-lesson-health-check.png)

**If it does not look right.**

| What the line says | What it means | What to do |
|---|---|---|
| `URL=NO_PROFILE` | You are not signed in. | Open the pane and sign in. |
| `SLUG=NULL` | No model is selected. | Pick a model (lesson 3). |
| `CTX=TIMEOUT` | Excel was too slow to hand over the saved sign-in. | Open the pane again and recalculate. If it stays, restart Excel. |
| `FETCH=FAIL` | The server was never reached. | Check your network. Ask your administrator if the PC trusts the server's certificate. |
| The cell shows `#NAME?` | Excel does not know the function. | See lesson 22. |

**Good to know.** The line holds no password and no private data. It is safe to send to support.

---

## 5. One number in a cell

**What you will learn.** How to show a Tessallite measure in a cell with `TESSALLITE.VALUE`.

**Why it is useful.** A formula fits anywhere: in a title, in a small table you drew yourself, in a sentence. It needs no PivotTable and no connection set up in the workbook.

**The idea.** The formula names the model and the measure. Excel hands the question to the add-in, the add-in asks Tessallite, and the answer comes back into the cell. The answer is for you: it follows your persona and your row security.

**Before you start.** Be signed in with `modely` selected.

**Steps**

1. Click cell `B1`.
2. Type `=TESSALLITE.VALUE("modely","base_amount")` and press **Enter**.
3. Click cell `B2`.
4. Type `=TESSALLITE.VALUE("modely","transaction_count")` and press **Enter**.

**What you should see.** For a moment each cell shows `#GETTING_DATA` or `#BUSY!`. Then `B1` shows the total base amount and `B2` shows the number of transactions. They are the same totals that a PivotTable on `modely` shows.

![A small table: the base amount and the transaction count in column B, and beside each the TESSALLITE.VALUE formula that produced it.](../assets/screencaps/excel-addin-lesson-one-number.png)

**If it does not look right.** If the cell says **Unknown column**, the measure name is spelled differently in the model; copy the technical name from the pane's measure list. If the cell says **Not signed in** or **No model selected**, do lessons 2 and 3.

**Good to know.** The results are real numbers, not text. You can add them, chart them and use them in other formulas. Give the cell any number format you like.

---

## 6. A number for one slice

**What you will learn.** How to get a measure for one member only, for example the base amount of card payments read by chip.

**Why it is useful.** You can build a small schedule by hand: names in one column and a live number beside each.

**The idea.** There are two ways. `TESSALLITE.VALUE` accepts extra pairs: a field name, then the member you want. You can give up to four pairs. `TESSALLITE.MEMBERVALUE` does the same for exactly one field and one member.

**Before you start.** Be signed in with `modely` selected.

**Steps**

1. In cell `B3`, type `=TESSALLITE.MEMBERVALUE("modely","base_amount","card_entry_mode_name","Chip")` and press **Enter**.
2. In cell `B4`, type `=TESSALLITE.VALUE("modely","base_amount","card_entry_mode_name","Chip")` and press **Enter**.
3. In cell `A6`, type `Chip`. In cell `B6`, type `=TESSALLITE.MEMBERVALUE("modely","base_amount","card_entry_mode_name",A6)` and press **Enter**.

**What you should see.** `B3`, `B4` and `B6` show the same number. It is smaller than the total in `B1`, because it counts only the Chip payments.

![The base amount of all payments, then the same smaller number three times for Chip payments: from MEMBERVALUE, from VALUE with a field and a member, and from MEMBERVALUE with the member taken from cell A6. Each formula is shown beside its result.](../assets/screencaps/excel-addin-lesson-one-slice.png)

**If it does not look right.** If the cell shows no number, or a number you do not expect, check the member name. Member names must be typed exactly as they appear in the data, including capital letters.

**Good to know.** In step 3 the member comes from a cell. Type another member in `A6` and the number changes. This is how a hand-built schedule fills itself.

---

## 7. A KPI in cells: value, goal and status

**What you will learn.** How to show the three parts of a KPI with `TESSALLITE.KPI`.

**Why it is useful.** You can put the number, its target and a traffic light on your own sheet.

**The idea.** A KPI has a value (the number now), a goal (the target) and a status. The status is `1` for good, `0` for in the middle and `-1` for poor. It is a number on purpose, so Excel can turn it into an icon.

**Before you start.** Be signed in with `modely` selected.

**Steps**

1. In cell `B8`, type `=TESSALLITE.KPI("modely","Average Transaction Value","value")` and press **Enter**.
2. In cell `B9`, type the same formula with `"goal"` in place of `"value"`.
3. In cell `B10`, type the same formula with `"status"`.
4. To show the status as an icon, click `B10`, then **Home**, **Conditional Formatting**, **Icon Sets**, and pick a set of three traffic lights.

**What you should see.** Three numbers: the KPI value, its goal (2,000 in this model) and its status (`1`, `0` or `-1`).

![The value, the goal of 2000 and the status 1 of the KPI Average Transaction Value, each with its TESSALLITE.KPI formula beside it.](../assets/screencaps/excel-addin-lesson-kpi.png)

**If it does not look right.** If the cell says the KPI is not found, check the name. A KPI is found by its name, exactly as the **KPIs** tab shows it. If a modeller renamed the KPI, change the name in your formula.

**Good to know.** The status is the same one the **KPIs** tab shows and the same one a PivotTable KPI shows. A KPI value can stay the same for up to 60 seconds, because the add-in remembers it for a short time. Lesson 21 shows how to ask for fresh values.

---

## 8. A named list in cells

**What you will learn.** How to fill a column with the members of a named list, using `TESSALLITE.LISTBYID`.

**Why it is useful.** A list such as "top countries" stays up to date in your sheet without you typing the names.

**The idea.** One formula returns many values. Excel puts the first in the cell with the formula and the others in the cells below. Excel calls this a spill. The formula finds the list by its ID, a long code that never changes even when the list is renamed.

**Before you start.** Be signed in with `modely` selected. Ask your modeller for the ID of the named list.

**Steps**

1. Click cell `D1`. Make sure the cells below it are empty.
2. Type `=TESSALLITE.LISTBYID("` then the ID, then `")` and press **Enter**.

**What you should see.** The members of the list, one in each cell, going down from `D1`. They are text. In this model the list `TopRegionsByValue` gives five city codes.

The checked list spilled all five text members **PAR, CAI, NYC, BER, BHM**. Saving, closing Excel completely, reopening and recalculating preserved the formula and complete spill. Your current list membership may change with data and access.

![Cell A2 holds a TESSALLITE.LISTBYID formula and the five members PAR, CAI, NYC, BER and BHM fill the cells A2 to A6. Cell B2 shows the formula as text.](../assets/screencaps/excel-addin-lesson-named-list.png)

**If it does not look right.** If the cell shows `#SPILL!`, something is in the way below the formula. Clear those cells. On an old Excel without spilling, only the first member is shown.

**If the cell shows `#CALC!`.** The list is truly empty: nothing in the data
matches it today. No member is added just to fill the cell.

**If the cell shows `#N/A` with a reason.** The list could not be read. Read
the cell's message. For example:

- The list was saved without its definition. The definition is the part that says which field, which measure and how many. Ask your modeller to open the list in the list editor of the web application, fill in the definition and save it, then save and deploy the model. The modeller can find such a list in **Model Health**, under the alerts, with its name.
- The list is an advanced list. The modeller typed it as an expression, and the add-in cannot work out an expression. Use the list in a PivotTable instead, or use **Insert as CUBESET** (lesson 17).

**Good to know.** There are three more functions that find a KPI by its ID: `TESSALLITE.KPIVALUE`, `TESSALLITE.KPIGOAL` and `TESSALLITE.KPISTATUS`. They return the same numbers as lesson 7.

---

## 9. A formula that names another model

**What you will learn.** What happens when a formula names a model that is not the one selected in the pane.

**Why it is useful.** You will know that a strange `#VALUE!` here is protection, not a fault.

**The idea.** The add-in works with one model at a time. A formula that names a different model must never show a number from the wrong model. So it shows an error.

**Before you start.** Be signed in with `modely` selected.

**Steps**

1. In cell `B12`, type `=TESSALLITE.VALUE("modelx","base_amount")` and press **Enter**. This names the model `modelx` on purpose.

**What you should see.** `B12` shows `#VALUE!`. The other cells keep their numbers.

![Two formulas: the one that names modely shows a number, the one that names modelx shows #VALUE!.](../assets/screencaps/excel-addin-lesson-another-model.png)

**If it does not look right.** If you did want the number from `modelx`, select `modelx` in the pane (lesson 3) and refresh (lesson 21). Then the `modely` formulas show the error and the `modelx` formula shows a number.

**Good to know.** One workbook can hold formulas for several models. Only the formulas of the model selected at that moment show numbers.

---

## 10. Save, close and open again

**What you will learn.** What is kept when you save a workbook that holds Tessallite formulas.

**Why it is useful.** You build a sheet once and use it every week.

**The idea.** Excel saves the formulas and their last calculated values. Recalculation asks the add-in for current numbers; a cached value alone does not prove the saved formula still works.

**Before you start.** Have the formulas of lessons 4 to 6 on the sheet.

**Steps**

1. Click **File**, then **Save As**. Choose a folder, type a name and click **Save**.
2. Close Excel completely.
3. Open the workbook again.
4. Press **Ctrl+Alt+F9**. This makes Excel work out every formula again.

**What you should see.** The cells still hold their formulas. After a moment they show the same numbers as before you saved. `A1` shows the health line again.

**If it does not look right.** If every Tessallite cell shows `#NAME?`, see lesson 22. If the cells say **Session expired**, open the pane and sign in again.

**Good to know.** You do not have to open the pane for the formulas to work. The add-in's formula part starts by itself when the workbook opens. On some versions of Excel it does not start by itself, and every Tessallite cell shows `#NAME?` until you insert the add-in again (lesson 22).

---

## 11. Open a workbook that someone made earlier

**What you will learn.** That a workbook with Tessallite formulas, made on another day, works when you open it in a new Excel.

**Why it is useful.** A colleague can send you a workbook, and it shows numbers for you.

**The idea.** The workbook remembers that it uses the Tessallite add-in. When it opens, Excel loads the add-in for it. The numbers are worked out for the person who opens it, with that person's sign-in and persona.

**Before you start.** The add-in is in your Excel and you signed in at least once (lessons 1 to 3). Excel is closed.

**Steps**

1. Open the workbook by double-clicking it.
2. Wait until the cells stop showing `#GETTING_DATA`.
3. If a cell still shows an old number, press **Ctrl+Alt+F9**.

**What you should see.** The formulas are still in the cells and show numbers. You did not open the pane.

**If it does not look right.** If the numbers differ from your colleague's, that can be correct: you may have a different persona or different row security. If every cell shows `#VALUE!`, check which model is selected in the pane (lesson 9).

**Good to know.** The workbook holds no password. Each person signs in with their own account.

---

## 12. Build a table in the pane

**What you will learn.** How to make a table on the sheet by picking fields in the **Analyse** tab.

**Why it is useful.** You get a grouped table without writing a formula and without setting up a PivotTable.

**The idea.** The **Analyse** tab has four boxes, called zones: **Values**, **Rows**, **Columns** and **Filters**. The picture in lesson 3 shows them. You put measures in **Values** and fields in **Rows**. The add-in asks Tessallite for that grouping and writes the answer to the sheet.

**Before you start.** Be signed in with `modely` selected. Click an empty cell where the table should start.

**Steps**

1. Click the **Analyse** tab.
2. Open the section **Measures** and find **base amount**. Use the small button on its row to add it to **Values**.
3. Open the section **Dimensions**. It is the list of fields. Find **account type**. Use the small button on its row to add it to **Rows**.
4. Click the **Table** button in the toolbar.

**What you should see.** A table on the sheet with one row for each account type and its base amount. The headings are the friendly names. Under the table is a small grey line that starts with **Source: Tessallite** and tells when the numbers were fetched and for which persona.

**If it does not look right.** If the buttons are greyed out, **Values** is empty: add at least one measure. If Excel asks whether to overwrite existing content, something is already in the cells the table needs. Say yes only if you meant to replace it.

**Good to know.** A field in **Columns** makes a cross-tab: its members go across the top. A very wide cross-tab is refused with a message that gives its size. Move the field to **Rows** to get the same numbers as a tall table. The **Chart** button draws a chart of the same result.

### Compare with last year

A time variant is a measure such as **Amount prior year**. Before using it, ask the model owner to:

1. Set the base measure's **Default date dimension** to the date the amount belongs to.
2. Create a time hierarchy on that date with a **Year** level, then create the **Prior year** variant of the base measure.
3. **Save** and **Deploy** the model. See [Configure Time Variants](../modelling/configure-time-variants.md).

In Excel, open **Measures** and expand the base measure to find its variants. Searching for a variant also finds it under its base measure when that base is available to you. Add the base measure and its prior-year variant to **Values**. Add **Year** from that date's hierarchy to **Rows**, then click **Table**.

Each row shows that year's amount beside the previous year's amount. An empty comparison cell means there is no matching earlier value; it does not mean zero. A year from a different date cannot choose the comparison period. Use a period of the variant's own date.

---

## 13. Filter a report in the pane

**What you will learn.** How to keep only some rows before the table is made.

**Why it is useful.** You can ask for one country, one channel, or the amounts above a limit.

**The idea.** A field in the **Filters** zone becomes a small chip. Click the chip to choose how to compare and what to compare with.

**Before you start.** Have the report of lesson 12 in the zones.

**Steps**

1. Add the field **country code** to **Filters**.
2. Click the chip that appears.
3. Under **Operator**, choose **Equals**.
4. Type `DE`.
5. Click **Apply**.
6. Click **Table**.

**What you should see.** The same table as in lesson 12, with smaller numbers: only the transactions of that country are counted. The grey line under the table names the filter.

**If it does not look right.** **Greater Than** and **Less Than** require exactly one comparison value. If the add-in rejects your filter, enter one value and try again.

**Good to know.** The operators are **Equals**, **Not Equals**, **Contains**, **Greater Than**, **Less Than**, **Date Range** and **In Set**. **Equals** matches one value, including any commas in it. Use **In Set** to match any of several comma-separated values. Put a value that contains commas in double quotes. A measure can also be a filter, for example a total above 10,000. A field filter picks rows before they are added up. A measure filter tests the totals after they are added up.

---

## 14. A local PivotTable from the pane

**What you will learn.** How to get an ordinary Excel PivotTable from the pane, and what the add-in puts in your workbook to make it.

**Why it is useful.** You can drag fields around in Excel's own PivotTable, without a connection to set up.

**The idea.** The add-in asks Tessallite for the grouped rows once. It writes them to a hidden sheet as an Excel table. Then it builds a PivotTable over that table. "Local" means the PivotTable reads from the hidden sheet in your workbook, not from the server.

**Before you start.** Have **base amount** in **Values** and **account type** in **Rows**, as in lesson 12.

**Steps**

1. Click the **Pivot** button in the toolbar.
2. Look at the PivotTable that appears on the sheet.
3. Right-click any sheet tab and click **Unhide**. Look at the list, then click **Cancel**.

**What you should see.** A PivotTable with the account types and the base amount of each. The base amount is a sum, not a count. In the list of hidden sheets there is a sheet named **Pivot Data**. It holds a table whose name starts with `_tsl_data_`, with a column **account type** and a column **base amount**. Every cell in the base amount column is a number.

**If it does not look right.** If the add-in refuses and names a measure, that measure cannot be added up again by Excel: an average, a balance, a time comparison or a calculated measure. Use the **Table** button for those. If the result is only part of the rows, the PivotTable is refused, because a part would look like the whole.

**Good to know.** The sheet is hidden so nobody sorts or edits the rows by accident. Hidden is not locked: anyone who can edit the workbook can unhide it. Do not share the workbook with people who should not see those rows.

---

## 15. Live formula or fixed number

**What you will learn.** How the **Live** tick box changes what a single-value insert writes.

**Why it is useful.** Sometimes you want a number that updates. Sometimes you want a number that stays as it was on that day.

**The idea.** With **Live** ticked, the add-in writes a `TESSALLITE.VALUE` or `TESSALLITE.KPI` formula. Without the tick, it fetches the number once and writes it as a plain number.

**Before you start.** Be on the **Analyse** tab. Click an empty cell.

**Steps**

1. Make sure **Live** in the toolbar is ticked.
2. On the row of the measure **base amount**, click the button **Insert as formula**. It looks like a sigma sign.
3. Click another empty cell.
4. Clear the **Live** tick.
5. Click the same button again.

**What you should see.** The first cell holds a formula that starts with `=TESSALLITE.VALUE(`. The second cell holds only a number. Both show the same amount now.

**If it does not look right.** If nothing is written in step 5 and a message talks about permissions, your row security gives you no rows for that measure. The add-in does not write a zero in that case, because a zero would look like a real answer.

**Good to know.** The tick box also controls whether Report Builder inserts a KPI scorecard as formulas or as fixed values. Tables, charts and PivotTables are not affected.

---

## 16. KPI cards

**What you will learn.** How to see every KPI of the model and put one on the sheet.

**Why it is useful.** You get the number, the goal and the status of a KPI with one click.

**The idea.** The **KPIs** tab shows one card for each KPI in the model, with its value now, its status and its trend.

**Before you start.** Be signed in with `modely` selected. Click an empty cell.

**Steps**

1. Click the **KPIs** tab.
2. Find the card **Average Transaction Value**.
3. Click **Insert Table** on the card.
4. Click another empty cell, then click **Insert Chart** on the card.

**What you should see.** After step 3: a small table with the KPI name, value, goal, status and trend. After step 4: a column chart that compares the value with the goal.

**If it does not look right.** If the tab says there are no KPIs, the model has none, or your persona does not include their measures. If a KPI that was just made is missing, it is not deployed yet.

**Good to know.** A button on the tab inserts all KPIs as one scorecard table.

---

## 17. Use a named list in a report

**What you will learn.** The two ways to use a saved named list in the pane.

**Why it is useful.** You can limit a report to "top five countries" without picking them by hand.

**The idea.** Add the list to a zone, and the table shows only the members of the list. A list that someone typed by hand always has the same members. A list with a rule, such as "the five biggest countries", is worked out again each time you refresh the table. If a country grows into the top five, it appears by itself. **Insert as CUBESET** writes Excel formulas with the members instead of a table.

**Before you start.** Be on the **Analyse** tab. The model must have a named list.

**Steps**

1. Open the **named lists** section of the library.
2. Add a list to the **Rows** zone, add a measure to **Values**, and click **Table**.

**What you should see.** A table with one row for each member of the list.

**If it does not look right.** The add-in can refuse to put a list in a zone, for example because the list has too many members or a blank one. The message says why. Use **Insert as CUBESET** for that list.

**Good to know.** **Insert as CUBESET** writes Excel cube formulas. They need a workbook connection named `Tessallite`; see [Named-list MDX composition](../integrations/named-list-mdx-composition.md).

---

## 18. Ask a question in plain words

**What you will learn.** How to ask the Tessallite agent a question and put the answer on the sheet.

**Why it is useful.** You do not need to know which fields to pick. You ask, and you get an answer with the numbers behind it.

**The idea.** The **Ask** tab sends your question to the Tessallite agent. The agent builds a query on the selected model, runs it for your persona, and writes a sentence about the result. The numbers come from Tessallite; the agent does not make numbers up.

**Before you start.** Be signed in with a model selected that is enabled for the agent.

**Steps**

1. Click the **Ask** tab.
2. Type a question, for example `What is the base amount for each account type?` and send it.
3. Wait while the answer is written.
4. Click **Insert Table** to put the result on the sheet.

**What you should see.** A sentence, the result as a table or a chart, and a notice that says **Complete**, **Preview** or **Partial**. After step 4 the table is on the sheet with the field names of the model as headings.

**If it does not look right.** If the answer says the model is not enabled for the agent, pick another model or ask your modeller. If the add-in refuses to insert, the answer has a calculation or a condition it cannot repeat exactly; nothing is inserted, so you never get a table that misses part of the answer. Ask again in a new chat.

**Good to know.** **Complete** means the whole answer is there. **Preview** means the answer is whole but the pane shows only some rows. **Partial** means a limit left some rows out. Click **Stop** to cancel an answer that is still being written. The pop-out button opens the answer in a bigger window, where you can save or copy it.

---

## 19. See the rows behind a number

**What you will learn.** How to open the detail rows behind a cell of a table the add-in inserted.

**Why it is useful.** When a number looks odd, the rows behind it explain it.

**The idea.** A table inserted by the add-in remembers which measure and which fields it was made from. So the add-in can ask Tessallite for the single transactions behind one cell.

**Before you start.** Have a table from lesson 12 on the sheet, with no field in **Columns**.

**Steps**

1. Click a number in the table.
2. Click **Drill through selected cell** at the top of the pane.
3. Choose the detail columns you want.
4. Insert the rows.

**What you should see.** The transactions behind the number, one row each, written to the sheet. You see only rows your row security allows.

**If it does not look right.** If the add-in says to select a cell in an inserted table, you clicked a cell that the add-in did not write. If it says drill-through is unavailable on a cross-tab table, insert the same report without a field in **Columns**. If it says **Access denied**, your persona may not drill through that measure.

**Good to know.** The modeller chooses which detail columns are offered.

---

## 20. Change the persona

**What you will learn.** How to look at the model as another persona, if you have more than one.

**Why it is useful.** You can check what another group of people sees.

**The idea.** A persona decides the measures, the fields, the ready-made filters and the rows you get. When you change it, every answer is worked out again for the new persona.

**Before you start.** Be signed in. You need more than one persona.

**Steps**

1. Click the project and model title at the top of the pane.
2. Choose another persona.
3. Refresh the workbook (lesson 21).

**What you should see.** The bottom of the pane shows the new persona. The lists on the **Analyse** tab may get shorter or longer. Formulas may show other numbers.

**If it does not look right.** If a formula now shows an error, the new persona does not include that measure. That is the persona doing its job.

**Good to know.** Changing the persona clears the values the add-in remembered, so no number from the old persona stays on screen after the refresh.

---

## 21. Refresh the numbers

**What you will learn.** How to bring every Tessallite number in the workbook up to date.

**Why it is useful.** You keep the workbook and get new numbers every day, without building anything again.

**The idea.** There are two refresh actions in the **Refresh** menu of the **Analyse** toolbar. **Refresh** forgets the remembered values and makes Excel work out every `TESSALLITE.` formula again. **Refresh sheet data** runs the tables on the current sheet again.

**Before you start.** Have formulas and an inserted table on the sheet.

**Steps**

1. On the **Analyse** tab, open the **Refresh** menu.
2. Click **Refresh**. Wait for the cells to update.
3. Open the menu again and click **Refresh sheet data**.

**What you should see.** The formulas show their newest values. The table is rewritten, and the grey line under it shows the new time.

**If it does not look right.** If a table was skipped, click **Show details** to see why. The usual reason is that the table needs more rows and your own notes are in the cells below it. Tessallite never overwrites them. Move the notes and refresh again. If your access no longer allows any row of a table, the table is left as it was and listed as skipped; it is not filled with zeros.

**Good to know.** The add-in always asks for the newest data. It has no setting for an older date.

---

## 22. What the messages mean

**What you will learn.** What each message or special cell value means, and what to do.

**Why it is useful.** A message is the add-in telling you why it did not show a number. It never shows a number that could mislead you.

| What you see | What it means | What to do |
|---|---|---|
| `#NAME?` in every `TESSALLITE.` formula | Excel has not loaded the add-in's functions in this session. This often happens after the Tessallite server was restarted while Excel was open. | Insert the add-in again: **Home**, **Add-ins**, **More Add-ins**, **SHARED FOLDER**, **Tessallite**, **Add**. Then press **Ctrl+Alt+F9**. |
| The pane shows "Formulas may not be active" | The same as above, noticed by the pane. | The same. |
| `#GETTING_DATA` or `#BUSY!` | The answer is on its way. | Wait. |
| `#CALC!` in a `TESSALLITE.LISTBYID` formula | The list is truly empty. Nothing in the data matches it today. | Check the list's conditions if you expected members. |
| `#N/A` with a reason in a `TESSALLITE.LISTBYID` formula | The list could not be read. The message says why. | Without a definition: ask the modeller to complete and save it, then save and deploy the model. Advanced list: use it in a PivotTable or use **Insert as CUBESET** (lessons 8 and 17). |
| `#VALUE!` in one formula that names another model | The formula names a model that is not selected in the pane. | Select that model, then refresh (lessons 9 and 21). |
| `#VALUE!` in every formula a few seconds after typing | The formula part of the add-in cannot reach the server, or does not trust its certificate. | Type `=TESSALLITE.DIAG()` (lesson 4) and send the line to your administrator. |
| "Not signed in" | The add-in has no sign-in. | Open the pane and sign in (lesson 2). |
| "No model selected" | No model is chosen in the pane. | Pick a model (lesson 3). |
| "Session expired" | Your sign-in ran out. | Open the pane and sign in again. |
| "Excel could not read the Tessallite session context" | Excel was too slow to hand over the saved sign-in. | Open the pane again and recalculate. If it stays, restart Excel. |
| "Unknown column: ..." | The model has no measure with that name. | Copy the technical name from the pane's measure list. |
| "Row-level security: your permissions grant you access to no rows for this query" | You are not allowed to see any row behind this number. | Ask your administrator if you need access. This is not a zero. |
| "Time-comparison measure '...' needs a date field on the report" | A prior-year or prior-month measure was asked for with no period. | Build the report in the **Analyse** tab with a year or month of the measure's date in **Rows**. |
| "Published model unavailable" | The published version of the model could not be read. | Ask your modeller to deploy the model again. |
| `#N/A` | The measure or the KPI part is not available for that cell. | Check the names in the formula. |
| The pane is blank, or its icons are black | The add-in page did not load over a trusted `https` connection. | Ask your administrator to run the PC setup of lesson 1. |
| "Connection lost. Checking again every 30 seconds." | The server cannot be reached now. | Wait. The banner goes away when the server is back. |

**Good to know.** If the add-in half-works after it was added and removed many times, its saved files in Excel may be mixed up. Close Excel, ask your administrator to clear the add-in cache, start Excel, insert the add-in again and sign in again.

---

## 23. Change models while a formula is waiting

**What you will learn.** What happens to an unfinished formula when you select another model.

**Why it is useful.** A late answer from the previous model must not appear as an answer for the current model.

**The idea.** The selected model and persona belong to the current session. A formula that explicitly names the old model becomes a wrong-model formula after the selection changes.

**Before you start.** Have access to the models **Model L** (`modell`) and `modely`, and keep the pane open. This check needs a real request that is still waiting; a request that already finished does not test a late response.

**Steps**

1. Select **Model L** in the pane.
2. In a spare cell, enter `=TESSALLITE.VALUE("modell","transaction_count","country_code","US","payment_status","FAILED")`.
3. While that cell still shows `#BUSY!` or `#GETTING_DATA`, select `modely` in the pane. Keep its normal permitted persona selected.
4. Wait for the old request to settle.
5. In another cell, enter `=TESSALLITE.VALUE("modely","transaction_count")`. Refresh the named-list formula from lesson8 as well.

**What you should see.** The old `modell` formula settles to `#VALUE!` because it names a different model. It must not leave a Model L number looking like a current modely result. The modely formula returns a number and its named list works again. The observed modely count was 100,000; compare with your current permitted view instead of assuming that count never changes.

**If it does not look right.** If the first formula completed before you changed models, you tested an ordinary completed-model switch. If a formula is meant to show the new model, change its model argument too. Use lesson22 for a session-expired or registration error.

**Good to know.** This check passed with a real pending Model L request and a modely selection in the production add-in. It does not certify a separate persona-only pending-request race or every pane workflow.

---

## Checks completed on 10 October 2026

The production add-in in Office 2021 passed all 22 custom-function steps, 15 saved-workbook steps and 8 cold-open steps, with no inapplicable steps. The checks verified native numeric values against independent source calculations, the complete five-member text spill, wrong-model errors, preserved formulas and fresh-process recalculation. Existing model/persona selections were also checked. Lesson 23 adds the actual pending model-switch check; its earlier attempt finished before the switch and did not qualify.

These successful runs update the earlier save/reopen limitation below. They do not prove the local PivotTable builder or every pane lesson. Native XMLA CUBE and PivotTable checks are in [Step-by-step Excel Scenarios](excel-scenarios-step-by-step.md); native BI checks are in [Step-by-step Power BI Scenarios](power-bi-scenarios-step-by-step.md).

## Lessons not run for this page

The following record describes the original 9 October walkthrough and its unsuccessful fresh-process attempt. Keep it as history; the dated checks above supersede the formula/save/reopen/cold-open rows only.

The formulas of lessons 4 to 9 were run in real Excel on the PC used to write this page, in the Excel window where a person had added the add-in, signed in and picked `modely`. Their pictures show the real results. In those pictures each formula was typed by the test tool, with a column beside it that shows the formula as text. The other parts were not run. They are written from the add-in itself, from its help page and from the automated tests.

| Lessons | What was not run | Why |
|---|---|---|
| 1, 2 | A picture of the steps. | The steps were done by a person. The test tool cannot click in Excel's add-in window or in the pane. |
| 10, 11 | Saving, closing and opening again. | The test tool worked in a workbook that a person had open, and it never saves or closes such a workbook. In an Excel that the test tool starts by itself, every Tessallite formula shows `#NAME?`, because Excel loads the add-in's functions only in the window where a person added the add-in. |
| 12 to 21 | Everything in the pane. | The pane is a web page inside Excel. The test tool can photograph it but cannot click in it. These lessons share one picture: the one in lesson 3, which shows the pane as a person left it. |
| 14 | The local PivotTable test. | The test checks a workbook that a person saves once from the pane. That workbook does not exist on the PC yet. |

---

## Lesson and test reference

This table is for engineers. It maps lessons to the automated real-Excel scenario files that check them, in `tessallite/tests/excel-xmla/scenarios/`. Lessons that are not listed have no real-Excel scenario.

| Lesson | Scenario files |
|---|---|
| 4, 5, 6, 7, 8, 9 | `30-addin-01-custom-functions` |
| 10 | `30-addin-02-save-reopen` |
| 11 | `30-addin-03-cold-open` |
| 14 | `30-addin-04-report-builder-pivot` |
| 23 | Actual production pane model switch while a Model L formula was pending; native request timing and settled cells checked separately |

---

## Related

- [Step-by-step Excel Scenarios](excel-scenarios-step-by-step.md)
- [Tessallite Excel Add-in](../integrations/excel-add-in.md)
- [Build a Report with the Excel Add-in](build-a-report-with-the-excel-add-in.md)
- [Excel Formulas That Stay Live](excel-formulas-that-stay-live.md)
- [Excel PivotTable Features](../integrations/excel-pivottable-features.md)
- [Excel Connection Problems](../troubleshooting/excel-connection-problems.md)

---

← [Step-by-step Excel Scenarios](excel-scenarios-step-by-step.md) | [Home](../index.md) | [Build a Power BI Report →](build-a-power-bi-report.md)
