# XMLA Server Contract - Excel Compatibility

## Windows sign-in ingress

For Windows authentication the published server URL is the gateway's HTTPS
listener, `https://<gateway-dns-name>:8080/api/v1/xmla/`. TLS terminates at the
gateway. An optional TCP pass-through ingress must keep each client connection
on its own gateway connection through both NTLM legs; an ordinary HTTP proxy
is not a supported Windows endpoint. Keep `GATEWAY_XMLA_PUBLIC_URL` and
`VITE_GATEWAY_URL` on this same origin. See
[Windows sign-in](../../../../docs/architecture/architecture_xmla-windows-sign-in.md).


## Overview

This document defines the XMLA (XML for Analysis) server contract for Excel compatibility. The gateway implements a traditional SSAS-style endpoint that allows Excel to connect using the Analysis Services wizard.

### Governed SQL execution

The gateway translates protocol expressions and forwards canonical SQL to
query-router Execute. It does not reinterpret generated SQL to choose a
shared-member endpoint. Query-router's existing conformed-member owner answers
eligible single-field DISTINCT/GROUP BY browsing, including aliases and zero
windows, through persona-bound fact-group reads. Its type, completeness and
source-collation refusals remain authoritative. Genuine axis fields absent
from gateway metadata remain in the projected/grouped SQL so ordinary binding
can reject a hidden or unknown field; they never disappear into a total.

Shared-field responses retain the executed key type, deployment identity,
security-rule IDs, child traces and receipt references. A response from a
different resolved deployment is refused by the gateway.

## Endpoint and tenant routing

Use the published XMLA server URL, for example
`https://gateway.example.com:8080/api/v1/xmla/`. Use the served scheme:
HTTPS for TLS, or HTTP for a listener configured without TLS. For the Excel
connection steps, see the [Excel XMLA Connection Guide](../../../help/integrations/excel-xmla-connection-guide.md).

On the server endpoint the authenticated JWT sets the tenant. A SOAP
`Catalog` property selects a published model view within that tenant. An empty
`Catalog` on catalogue discovery lists accessible views in the caller's
tenant. An unknown catalogue in a model-specific request produces a fault.
An empty Execute handshake is valid; an analytical Execute must resolve a
model view.

## SSAS-Compatible Capability Flags

DISCOVER_PROPERTIES (`mdschema._rows_properties`) returns:

| Property | Value | Description |
|----------|--------|-------------|
| `ServerName` | `Tessallite` | Server name |
| `ProviderVersion` | `XMLA_PROVIDER_VERSION` (default `16.0.0.0`) | Provider version |
| `DBMSVersion` | same as `ProviderVersion` | The server version ADOMD.NET (Power BI) reports |
| `MdpropMdxSubqueries` | `47` | MDX subquery and drill-through capability flags |
| `MdpropMdxDrillFunctions` | `3` | Drill function support |
| `MdpropMdxNamedSets` | `15` | Named set support |
| `MdpropMdxDdlExtensions` | `31` | MDX DDL flags, including the session cube support used by Excel Group |
| `Catalog` | the active catalog | Echoed; Excel concludes the catalog does not exist without it |
| `Content`, `Format`, `AxisFormat`, `DataSourceInfo` | `SchemaData`, `Tabular`, `TupleFormat`, `-` | Read/write session properties |

`MdpropMdxSubqueries` includes the drill-through bit consumed by Excel Show Details for the statement's subselects, including Timeline date ranges. Known integer properties retain integer types and zero values when no flags are advertised.

`DISCOVER_LITERALS` advertises a 392-character catalogue-name limit, covering
the persisted tenant, project, model and persona slug bounds plus the optional
fact-group suffix. Catalogue names are preserved without truncation. Native
MSOLAP selection of long names remains an acceptance check; the advertised
bound follows the names this producer can emit.

DISCOVER_DATASOURCES (`mdschema._rows_datasources`, used by the tenant and the server-level endpoint) returns one data source whose `ProviderType` lists `MDP` and `TDP`, one element each, as Analysis Services does: the gateway answers MDX and DAX.

### Response envelope

Every answer (`_soap_response`) declares the XMLA namespace as the envelope's default namespace, so the unprefixed `<return>` inside `DiscoverResponse` / `ExecuteResponse` is an XMLA element, as Analysis Services writes it. Excel's MSOLAP provider also accepts `<return>` in no namespace; the ADOMD.NET client in Power BI Desktop refuses such a response ("The server sent an unrecognizable response").

## Request Flow

Excel discovers the server's single datasource, then lists catalogues available
to the signed-in user. After the user selects a catalogue, Excel sends that
name as the `Catalog` property on model metadata requests and queries.

| Request type | Catalogue handling |
|--------------|--------------------|
| `DISCOVER_DATASOURCES` | Returns a single server datasource |
| `MDSCHEMA_CATALOGS`, `DBSCHEMA_CATALOGS` | Without `Catalog`, list accessible catalogues in the authenticated tenant. With `Catalog`, narrow the list to that view |
| `DISCOVER_PROPERTIES` | Returns server capabilities and echoes the active catalogue when supplied |
| `DISCOVER_SCHEMA_ROWSETS` | Lists available rowset types |
| `MDSCHEMA_CUBES`, `MDSCHEMA_DIMENSIONS`, `MDSCHEMA_MEASURES` | Return metadata for the selected catalogue |
| `DISCOVER_CSDL_METADATA` | Describes the selected Tabular model in the `METADATA` column |
| `DISCOVER_CALC_DEPENDENCY` | Returns a conformant empty rowset |
| `Execute` | Model statements resolve the catalogue in the authenticated tenant. The empty connection handshake needs no catalogue |

### Field list authority

For a selected model and persona, the gateway requests the query router's
bound field surface. The router binds `SELECT * FROM <model> LIMIT 0` for a
single-fact model. For a multi-fact model it binds the fields for the governed
fact-group surface. Discover rowsets and Execute metadata use the returned
measure, dimension and hierarchy identities. The binder and router apply
persona and column security before the gateway formats the XMLA rowsets. A
hierarchy appears only when every declared level survives the bind. Hidden KPI support members
are protocol rows, not model fields in Excel's visible field list. The four
Info measures describe model trust metadata and are advertised in Discover for
every persona. Execute serves their trust values without a source query and
refuses a dimension breakdown.

An explicitly named auto-hidden join key can be used as a slicer when the
router binds it for the caller. The gateway uses that bind for member
resolution while Discover continues to use the field list.

## Canonical Member Identity Across Discovery and Execute

`MDSCHEMA_MEMBERS` and every `Execute` axis must emit the same
`MEMBER_UNIQUE_NAME` for the same regular member. Excel keys PivotCache members
by this value; a member returned on an axis under a different name is not the
member that Excel discovered, even when its caption and value match.

The grammar is selected by hierarchy shape, not by response path:

- A flat attribute hierarchy has one data level and uses
  `[Dimension].[Hierarchy].[stable-key]`. Ordinary text retains its spelling,
  for example `[Store].[City].[Berlin]`. Non-text keys and reserved text
  spellings carry type tags. This includes text that looks like a number,
  boolean, null or JSON value, empty text, `(blank)` and text beginning with
  the codec prefix. HTTP member discovery uses the same key segment in
  `member_ref`. An ordinary published text name resolves to its member
  ahead of another member's equal caption. Execute looks up these names
  together per hierarchy. Other untyped names, including reserved spellings,
  match legacy key spellings and captions across the caller's complete
  visible sibling domain. Discover resolves this domain before applying tree
  operations. WHERE and subselects apply the same rule, including selections
  from expanded sets. A unique match resolves to its member key. If several
  members match, specify an explicit typed key to select the intended member.
- A multi-level hierarchy uses
  `[Dimension].[Hierarchy].[Level].&[ancestor-key]...&[stable-key]` so a child
  key repeated under different parents remains unambiguous. Discover resolves
  each segment against visible siblings at its declared level. Typed segments
  match by value and type. Equivalent key and caption references use the same
  governed origin metadata for tree operations, including with a member-name
  restriction.
- The All member remains `[Dimension].[Hierarchy].[All]`. Excel receives that
  identity as `ALL_MEMBER`, `DEFAULT_MEMBER`, the `(All)` level member, and every
  requested Execute rollup tuple. Its root `PARENT_UNIQUE_NAME` is XML null:
  absent in the optional Discover rowset cell and `xsi:nil="true"` in Execute.
- Captions are display text only and never replace the stable key in a unique
  name.
- Spark timestamps that represent instants keep their offset in the member key.
  Two instants can share one local caption when daylight saving ends. They
  still have separate keys and select separate rows. If a saved wall-clock key
  cannot be verified as a member, Excel reports that the member must be selected
  again. If an untyped local key or caption matches both visible instants, the
  query asks for the typed unique name.
- A level below the first one that is listed on its own
  (`[H].[H].[City].Members`, with or without a measure, whatever stands on the
  other axis) follows the same rule:
  each member carries its ancestor keys and names its real parent, and the
  model is asked for the level together with the levels above it, so two
  members with one key under different parents stay two members.
- Members of one level listed by key on an axis
  (`{[H].[H].[City].&[DE]&[Berlin]}`, or the last key alone,
  `[H].[H].[City].&[Berlin]`) are the same members: each carries its own
  level, its ancestor keys and its real parent, whichever level it is. This is
  what Analysis Services documents (intrinsic member properties are "the same
  regardless of context"). A list that mixes levels or hierarchies is not
  covered by this rule.
- A list of members of a plain field (fixed, or chosen by `TopCount`, `Filter`
  or a named set) beside a drilled field keeps the totals of the drilled field:
  one total for each member of the list, from its own governed query limited to
  the list's members. The members are chosen once, before any total, and keep
  the order of the list unless `Hierarchize` orders them.
- A total listed before its first level (`{[D].[H].[All], [D].[H].[L].Members}`)
  inside `CrossJoin`, `Head`, `Tail`, `Subset`, `NonEmpty` or `Distinct` is the
  set `DrilldownLevel({[D].[H].[All]})` and is answered like it. Any other list
  of several levels inside another set is refused.
- A list that selects no member is a restriction, not the absence of one. On an
  axis it empties the whole axis, also beside another field; in a slicer or a
  subselect no number is shown.

### Order of the tuples on an axis

The members of a tuple and the order of the tuples follow the order in which
the statement writes its sets. `CrossJoin(<field>, <hierarchy level>)` returns
the field's member first in every tuple and varies the hierarchy level inside
each member of the field, whichever of the two is a defined hierarchy.

A field and a hierarchy level may name the same model column, on one axis or on
both. Each keeps its own members, and a cell has a value where both name the
same column value.
Lists of different members of one column on the two axes are supported when
each axis is only a list of members; any other form is refused, also the
children of one member beside a list of other members of its column.

One hierarchy, or one plain field, stands on one axis only. A statement that
places it on both is refused.

An All member written as one set of a cross join
(`CrossJoin({[D].[H].[All]}, <set>)`) is that single member, as
`[D].[H].[(All)].Members` is: the model is not grouped by the field and every
tuple holds the All member in that position.

### Members without data in a set of several levels

`{[D].[H].[All], [D].[H].[Year].Members}` and
`{[D].[H].[Year].Members, [D].[H].[Month].Members}` show every member the
governed member query returns to the caller. A member without data keeps its
place with an empty cell; `NON EMPTY` leaves it out. Without `NON EMPTY` the set
is refused when a member without data meets a calculation of the statement,
because that calculation can still have a value. A cut-off result is refused.

A member of such a set written with its full path of plain keys
(`[D].[H].[Quarter].&[2025]&[1]`) names the source values the keys spell, as
when the member is asked alone. A path that no member has is refused.

### Members without data on an axis

A field or a hierarchy level on an axis without `NON EMPTY` lists its members
with and without data. Filters on the hierarchy's own levels, written through
the hierarchy or through the fields of those levels, shorten the list of a
hierarchy level: cities under a filter on one country are that country's
cities. A field's list is shortened only by filters on that field. Any other
filter changes the cells, not the list. An axis that is one list of written
members keeps those without data too, and so do `Head`, `Tail`, `Subset` and
`Order` over the members of a field or level. A written member that the model
does not have is left out. The members stay when no cell of the answer has
data, and a calculation has its value where members without data meet.
`NonEmpty(<set>, <measure>)` leaves out members without data, as `NON EMPTY`
does. More members than the discovery limit are refused.

An axis that crosses several sets lists every combination of their members, and
a total beside a member without data has its row too. A level below the first
one stands only below its own parents, and two sets that share a column agree on
it. A set whose members the statement chose, such as a ranking, a value filter
or a list of tuples, takes part with the members it returned. The combinations
are counted before they are built: more than the result row limit
(`result.max_rows`) are refused. Beside a calculated or grouped member of a
field, only the combinations that have data are listed.

### A hierarchy named without its dimension

`[Geography].[Country].Members` means the same as
`[Hierarchies].[Geography].[Country].Members`, on an axis, in a slicer, in a
calculation and in a saved set. When several hierarchies the caller can see have
the name, the statement is refused and the message lists their full names.
A hierarchy written behind a first part that names nothing in the model, such as
`[Region].[Geography]`, is refused and the message gives its full name.

A hierarchy standing alone on an axis or in a named set's expression, by its
short or its full name, is its default member, the All member:
`{[Hierarchies].[Geography]}` returns one row with the overall total. Write
`.Members` to list the members. The arguments of a drill function that name the
hierarchy to drill on still mean the hierarchy.

The All member may be written `[All]` or with its level, `[(All)].[All]`.
The All member is answered in a plain list, `{<All member>, <level>.Members}`,
and in `DrilldownLevel({<All member>})`. Inside another set function, or listed
or joined with one, it is refused with a message that names the function. So is
`DrilldownLevel({<All member>})` listed beside chosen members.

### DrilldownMember

`DrilldownMember` keeps the totals of its first set and adds none. Its second
set names the members to expand, `{<members>}`, or the members not to expand,
`{-{<members>}}`. A member that a filter hides expands nothing, and one not to
expand may be absent; without a filter, a member to expand must exist.
Beside a third argument it can also be the whole level of a field,
`<level>.Members`. Any other second set is refused: a total, an empty set, a
function or a difference of two sets. To expand a member of a hierarchy, the first set is a
whole level, `DrilldownLevel({<All member>})` or a drill on one of these, and
not a list of members. To expand by another field, named in the third argument,
the first set holds that field as its total. Two nested calls that expand by the
same field are refused: one call names all the members.

An expansion by another field is answered where the member to expand and the
field are ordinary fields. Beside a hierarchy of several levels it is refused,
with the hierarchy as either of the two.

Excel closes an item of a PivotTable with one call for each field that has a
field below it, nested, and with calls of its own on each axis. Each call is one
rule on the finished rows: the items of the third argument stay only below an
expanded member. The totals are computed before the rules apply, so closing an
item changes no value. An axis with a call that no
rule answers is refused.

`DrilldownLevel` over chosen members of a hierarchy, written or filtered, is
refused, because the members below them would be missing: the list
`{<member>, <member>.Children}` answers it. A member with nothing below it is
returned alone. `DrillupMember`, `DrillupLevel` and `ToggleDrillState` are
refused.

### Members left out with a minus sign

`-{<members>}` and `<set> - <set>` are read only as the second set of
`DrilldownMember`. On an axis, in a subselect or in `WHERE` they are refused.

### Member selections on a multi-level hierarchy

A selection of key-path members (on an axis, in `WHERE`, or in a subselect)
restricts the model query sent to the query router as follows.

- Members of one level under one parent, or the complete product of their keys:
  one list per level field.
- Members under different parents (December 2023 and January 2024) or of
  different levels (all of 2023 and January 2024): an OR of one condition per
  selected member, each carrying that member's own ancestor keys. The result is
  exactly the selected members.
- A range and a member list on the same field: both apply (the intersection).
- A range whose two ends sit under different parents (November 2023 to
  February 2024): a comparison over the level fields together. This needs every
  level field in the range to have a numeric or date type, because only those
  sort in period order. With text keys the request is refused and the message
  says to select the periods individually or keep the range inside one parent.
- A KPI slicer accepts one member list per field. A KPI slicer that selects
  members under different parents or of different levels is refused; the KPI's
  underlying measure supports the selection.

An explicit set of tuples can use independent member filters when the tuples
form the complete product of those filters. On a subselect axis, a correlated
selection such as `{(US, Bikes), (UK, Cars)}` retains its exact tuple alternatives.
The slicer translator still requires a complete product for a plain tuple set
in `WHERE`. A union of literal `CrossJoin` branches or tuples wrapped in
`Hierarchize` or `Distinct` can retain its tuples as alternatives. These
wrappers preserve the population being filtered.
If a branch cannot be resolved to literal member coordinates, the gateway
refuses the selection. When a slicer or subselect selects both the All member
and lower members of the same hierarchy, All includes the full population of
that hierarchy within the other query restrictions.

A subselect axis can use `Iif` with a condition the statement set evaluator
can resolve and an explicit set of members or tuples as the selected result.
Only that result participates in the population filter. Conditional selections
that cannot be resolved are refused. A `CrossJoin` with an empty input selects
an empty subcube, including when the other input names members.

### Children of a hierarchy member

`<member>.Children` on a defined hierarchy is the next level under that member.
`[H].[H].[All].Children` is served as the first level's members.
`[H].[H].[<level>].&[k1]...&[kn].Children` is served as the next level's members
inside a subselect on the parent member, so the source is asked only for that
member's children. Each child is named by its full key path and its parent is
the member that was asked for, the same names an expanded Rows axis carries. A
member of the last level has no children. Excel sends these requests when a
hierarchy is browsed in a report filter.

A hierarchy member written by its caption, with or without its level, is looked
up in the caller's own members and read as its full key path, on an axis as in a
slicer. A caption without a level names a first-level member. A caption that
matches no member or several is refused. `Parent`, `FirstChild`, `NextMember`
and the like of a named member are not supported on an axis and are refused.

`<H>.CurrentMember.Children` written directly on an axis, with no slicer on the
statement and no function iterating over `<H>`, is the children of the All
member (the hierarchy's default member).

In a slicer or a subselect, `<member>.Children` selects the rows of that member;
for a member of the last level it is the empty set. The children of the All
member restrict nothing in a subselect. Every other member function there
(`FirstChild`, `Parent`, children inside a ranked, filtered or excluded set) is
refused, and so is a slicer of children beside a calculated member over the same
hierarchy: a restriction that is not applied never answers with the full
numbers.

For member discovery, `TREE_OP=1` returns immediate children and
`TREE_OP=16` returns every descendant through the last declared level.
The loader follows complete, governed parent-bounded previews using full typed
ancestor paths. Combined navigation flags return each requested relative once.
An explicitly typed key can resolve by its full coordinate when the preview
page omits it. The lookup retains the same caption and sibling ordinal.
Legacy keys and captions still require a complete sibling preview to detect
multiple visible matches.
The resolved deployed version stays pinned throughout the member request.
The existing `gateway.subtotal_grain_max_queries` budget bounds preview calls;
`MEMBER_DISCOVERY_LIMIT` bounds the complete member population. A filled
preview cap, failed ancestor bound or exhausted budget refuses the request
instead of presenting a partial descendant list as complete.

### The filter list over an existing selection

With members already ticked, Excel reopens a filter list with one statement:

```
WITH MEMBER [Measures].cChildren AS
       'AddCalculatedMembers(<H>.currentmember.children).count'
     SET FilteredMembers AS '{<ticked member>, ...}'
SELECT {[Measures].cChildren} ON ROWS,
       Hierarchize(Generate(FilteredMembers, Ascendants(<H>.currentmember)))
       DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS
FROM [cube]
```

The answer holds every ticked member with its ancestors up to the All member,
parents before children, each once, with the properties asked for. The cell
under a member is the number of children it has (0 for a member of the last
level). A ticked member that does not exist is left out. With `{<H>.[All]}`
the answer is the All member alone. The members come from the
`<member>.Children` requests above; no measure is read.

### Member counts

`<level>.Members.Count` and `<level>.AllMembers.Count` (Excel sizes a slicer
and a Timeline with `[__XLolapslicermembercount]`) are the number of members
the level's member list returns. No measure is read.

### Sets declared in a statement

A statement may declare sets of its own (`WITH SET <name> AS <set>`) and refer
to them by name in later sets, in calculated members and on the axes. Each
declared set that is referred to is evaluated once, in the context of the
statement's cube and slicer (a static set), and its members are written in
place of every reference. A set nothing refers to is not evaluated. A name
that is neither declared in the statement nor a saved set of the model is
refused, also when it is written directly on an axis (`SELECT {NoSuchSet} ON
0`, or inside a function on the axis): the fault is "The set <name> is not
defined in this statement or in the model." and no query is run.

Over member lists the gateway evaluates `Union` (with `ALL`), `Except`,
`Intersect`, `CrossJoin`, `SubSet`, `Head`, `Tail`, `Iif(<condition>, <set>,
<set>)` and `.Count` / `Count(<set>)`, with whole-number arithmetic and
comparisons in positions and conditions. Any other set is evaluated as it is
when written on an axis.

### Statements that name no measure

A statement that names no measure is a valid statement and is answered without
one. The gateway never chooses a measure for it, so no answer depends on which
measures a model has or on their order.

- A member list (`SELECT {<level>.Members} ON 0 FROM [cube]`, with or without
  `NON EMPTY`, which is what Excel sends for a field on Rows with nothing in
  Values) is the governed member request for the field. With `NON EMPTY` and a
  slicer or subselect it holds the members that exist in the model under those
  selections; its cells are empty.
- A statement with no measure and no field to list (`SELECT FROM [cube]`, an
  All member alone, with or without a slicer) asks the model for nothing. The
  axes hold what the statement names and every cell is empty.
- `TopCount` / `BottomCount` rank an empty value as zero (Analysis Services):
  the SQL sort key is `COALESCE(<measure>, 0)`. SQL clients keep PostgreSQL's
  NULL ordering.
- A measure named only to rank or filter a set (`TopCount(<set>, 2,
  [Measures].[m])`, `Filter(<set>, [Measures].[m] > 5)`) chooses the members;
  it is not asked for. With no measure on an axis or in the slicer, the cells
  of such a statement are empty and the slicer axis names no measure. A
  measure that is also on an axis or in the slicer keeps its values.
- `CrossJoin(Filter(A, measure condition), B)` evaluates the complete inner
  Filter through governed Execute at A's grain, then crosses only its returned
  members with B. `Filter(CrossJoin(A, B), condition)` tests the pair grain.
  The inner request retains the calling catalog, actor, persona, deployed
  version and its owning subselect/slicer. Canonical typed member paths retain
  ancestor columns when selected members cross a regular member set. Expanded
  mixed-grain Filter forms that the existing set owner cannot evaluate remain
  explicit faults.
- `MDSCHEMA_HIERARCHIES` advertises no `DEFAULT_MEMBER` for `[Measures]`: the
  cube has no default measure.
- A DAX statement from which no column and no measure can be read is refused
  with that reason; it is not run over the model's measures.
- A DAX table expression that names no column and no measure (`EVALUATE 'T'`) is
  refused with that reason; it is not run over the model's measures. A `ROW` of
  constants is answered with those constants.
- DAX measure qualifiers and FILTER source tables retain their relation identity
  through translation and are bound by the query router against the selected
  model. Unknown or unrelated tables are rejected. A FILTER comparison names
  its source table, or uses an unqualified column in that table's row context;
  conflicting table references are refused.

### NonEmpty

`NonEmpty(<set>, <measures>)` returns the members of the set that have a value
for at least one of the named measures. Exactly those measures are read, and they
are not part of the positions on the axis. The
second argument may also be the cross join of member sets of other hierarchies
and measures, which is how Excel passes the other selections on a report. The
first argument is evaluated in the original statement context. The second
argument then supplies the coordinates at which to check those members, with
All leaving its hierarchy unrestricted. The surviving members keep their
original order. Any other tuple set in the second position is refused.

This holds in a named set, in a subselect and on an axis. The second set never
adds a field to the axis, and the values shown are those of the report. On an
axis, a hierarchy in the second set that the slicer (`WHERE`) also names is
refused. The members of one level in the second set are checked together in one
query, each on its own coordinate. All, another level, and each member of a
hierarchy that the first set also holds take one more query.

With no measure named -- `NonEmpty(<set>)`, or a second argument that holds
only members of other hierarchies -- no measure is read. The result is the
measure-less member request for the set under the statement's slicer and those
selections: the members of the set that exist in the caller's model in that
context. A prior-period or period-to-date measure is never read unless the
statement names it.

### Slicer tiles

Excel lists the tiles of a slicer with one statement: the members that have
data (`NonEmpty` over the measures in Values and the other selections; with
nothing in Values, over the other selections alone) first, the others after
them, and

```
MEMBER [Measures].[__XLRelated] AS
  Intersect(<hierarchy>.CurrentMember, <set of members with data>).Count
```

A calculated measure of the form `Intersect(<H>.CurrentMember, <set>).Count`
(or `Count(Intersect(...))`) is 1 for a member of `<H>` on rows that is in the
set and 0 for one that is not, as an integer. No measure is read for it. It is
supported on the columns axis with `<H>` alone on rows.

### A measure with no value at a grain

A prior-period or period-to-date measure is calculated for a period. The query
router reports a grain that holds no period of the measure's date with a typed
outcome, after binding and every security check; a security refusal is never
treated this way and still fails the whole result.

- **Periods chosen by a filter that give the measure no defined set of rows**
  (a broken run of periods for a previous-period or trailing measure; several
  periods for a measure built on a distinct count): the same typed outcome,
  with a reason that says to choose one period or an unbroken run. The
  gateway treats it like every other grain without a value.
- **A total above a period** (a grand total, or a subtotal above the time
  level, on a report that has the period elsewhere): the measure's cell at
  that grain is empty and the rest of the result is returned, as in Analysis
  Services. A calculated measure over it follows the empty-value rule for
  client-written MDX (one empty operand counts as zero).
- **A statement with no period at all** (no period of the measure's date on
  an axis, and none chosen by a filter: a member or several members of a
  period level in the slicer or a subselect, or a date range, are the
  statement's periods and the measure is calculated for them by the query
  router).
  What happens depends on how the statement uses the measure:
  - **The statement displays the measure** (it is named on an axis or in the
    slicer): the whole Execute fails with one SOAP Client fault and no cell
    data. The fault text is the query router's reason, which names the measure
    and says a date field is needed; when the field list shows the measure
    under a caption that differs from its name, the caption is put in front.
    The statement is not asked again without the measure.
  - **Only a calculated member reads the measure** (declared in the statement,
    or created earlier with `CREATE SESSION MEMBER`): the statement succeeds
    and every cell of that calculated member is an XMLA cell error,
    `<Cell CellOrdinal="n"><Value><Error><ErrorCode>2147500037</ErrorCode>
    <Description>reason</Description></Error></Value></Cell>`, with the same
    reason. Other measures keep their values and totals. A cell that carries
    an error is not empty: `NON EMPTY` and `NonEmpty` keep its position. Excel
    shows such a cell as `#VALUE!` and does not display the description. This
    is what lets Excel create a calculated measure: it tests a new one with
    `SELECT {<measure>} ON 0 FROM [cube]` and abandons it if that fails.
  - **Both in one statement**: the displayed measure decides; the Execute
    fails.
  - **A statement this gateway writes itself** to evaluate part of a client
    statement (a named set, the `NonEmpty` "has data" test of a slicer, a
    member list) reads its measures as operands: such a measure is a cell
    error there and never fails the client's statement.

The gateway does not decide which measures need a period or whether a report
has one. The query router does, with the typed outcome below; the gateway only
maps that outcome to a failed statement or a cell error by where the statement
names the measure.

The query-router reports this as the typed outcome
`measure_undefined_at_grain` (HTTP 422, naming the measures), raised after
binding, the persona gate, column security and row security. Only that outcome
is treated this way. Any other failure of a required grain, a security refusal
included, still fails the whole Execute with one SOAP fault and no partial
result. `TopCount`, `BottomCount` or `Filter` by a measure with no value at the
statement's grain is refused with the reason. A SQL (JDBC) query for such a
measure keeps the refusal message.

### Repeated measures on an axis

A measure listed more than once in the measure set of an axis
(`{[Measures].[a],[Measures].[a]}`) has one axis position and one set of cells
per listing, in the order written. The measure is queried once. `Distinct`,
`Union`, `Intersect` and `Except` return each member once.

### Date fields and the Excel Timeline

A level whose members are calendar dates is typed as a date everywhere:

| Where | Value |
|---|---|
| `MDSCHEMA_LEVELS.LEVEL_TYPE` | time unit code: year 20, half year 36, quarter 68, month 132, week 260, day 516 |
| `MDSCHEMA_LEVELS.LEVEL_DBTYPE` | 7 (date) for a date level, 130 (text) otherwise |
| `MDSCHEMA_HIERARCHIES.HIERARCHY_ORIGIN`, `MDSCHEMA_LEVELS.LEVEL_ORIGIN` | 6 (attribute and key attribute) for a flat date field of the `[Time]` dimension |
| `MDSCHEMA_DIMENSIONS.DEFAULT_HIERARCHY` of `[Time]` | The time hierarchy the modeller chose as the model's default time hierarchy, when the caller can see it. Otherwise the first date dimension (a single date field) by name; in a group that holds hierarchies only, the first hierarchy by name. Never the order a list arrived in |
| `MDSCHEMA_PROPERTIES` `MEMBER_VALUE` `DATA_TYPE` | 7 for a date level, 130 otherwise |
| Execute axis `MEMBER_VALUE` | `xsi:type="xsd:dateTime"`, ISO value, for a member of a date level |

Date levels are the Day level of a time hierarchy (when its key is a date) and
the single level of a flat date or timestamp field. In a hierarchy that has a
date level, `MEMBER_VALUE` is declared without one fixed type and every member
states its own (`xsd:dateTime` or `xsd:string`). Other hierarchies are
unchanged.

Excel bases a Timeline on a key attribute of a time dimension whose member
value is a date. It reads the member value type with one request,
`MDSCHEMA_PROPERTIES` restricted to `PROPERTY_NAME = MEMBER_VALUE` and a
`PROPERTY_TYPE` mask that includes internal properties (4; Excel sends 5), and
stores it in the pivot cache (`memberValueDatatype`). That request is answered
for Excel with one `MEMBER_VALUE` row per level, `PROPERTY_TYPE` 4. It is not
the `PROPERTY_TYPE = 1` member-property enumeration, which stays empty for
Excel (see "Native Excel All-member and rollup contract").

Before it draws the Timeline Excel asks for the first and the last date:

```
WITH MEMBER [Measures].[__XLTimeValue] AS <H>.CurrentMember.MemberValue
     SET __XLNonEmptyMembers AS
       NonEmpty(<H>.Levels(1).Members, [Measures].[__XLTimeValue])
SELECT {[Measures].[__XLTimeValue]} ON 0,
       Union(BottomCount({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue]),
             TopCount({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue])) ON 1
FROM [cube]
```

This exact shape is answered with two members: the one with the earliest date
and the one with the latest, in that order, each with its date as an
`xsd:dateTime` cell. The field's member request (same model, same filters) is
asked for the minimum and the maximum of the field through the governed
Execute path, and the two members are then requested by key; the field's whole
member list is not read. A field with no date-valued member is refused.

The Timeline's range statement puts the range in a subselect:

```
FROM (SELECT Filter([Time].[d].Levels(1).AllMembers,
        ([Time].[d].CurrentMember.MemberValue >= CDate("2025-12-01")
         AND [Time].[d].CurrentMember.MemberValue < CDate("2026-02-01")))
      ON COLUMNS FROM [cube])
```

This exact shape is read as a date range on the field (start included, end
excluded, or included when written `<=`) and applied to the detail query, every
subtotal query and drill-through. Any other `Filter()` in a subselect is
refused. The range written as two members (`[..].&[a] : [..].&[b]`) is also
supported.

### DRILLTHROUGH

A `DRILLTHROUGH` statement (the request Excel sends when a number is
double-clicked) returns a Rowset. What it holds follows from the cell's own
tuple (the statement's WHERE and axes; a subselect filters the rows but is
not part of the cell):

- **Step down.** Exactly one hierarchy has a member in the tuple at a level
  with a level below it: the gateway asks the query router for the next level
  of that hierarchy (`hierarchy_id`). The rows are that member's children,
  each with the measure's value at its default aggregation; the cell's own
  coordinates are the leading columns, then the next level, then the measure.
  For an additive measure the rows add up to the cell.
- **Detail rows.** In every other case the gateway asks for detail rows
  (`detail_rows: true`): no hierarchy member in the tuple (plain attributes,
  the grand total), the (All) member, a member at the lowest level of its
  hierarchy, or two or more hierarchies that could each be stepped down.
- No hierarchy is chosen by name, alphabetical order or position in the
  model. The decision is one function, `_step_down_hierarchy` in
  `src/dax/drillthrough_handler.py`.
- A hierarchy is one the modeller defined; a plain attribute is not one. Its
  levels are the levels published as dimensions, in the hierarchy's order.
- The columns of detail rows are the query router's rule: the measure's drill-through column
  set; otherwise the model's default drill-through columns; otherwise every
  attribute of the model that can be listed beside a row of the measure's
  table, by name: the attributes of that table and of the tables it looks up
  (each hop of the join path declared many-to-one or one-to-one from the
  measure's side). An attribute whose join can repeat the measure's rows, or
  has no declared cardinality, is not one of them, so the rows add up to the
  cell. The measure's value is the last column. The cell's own coordinates are added in front when they are not
  already among the columns.
- The rows are read from the caller's persona model. A column that model does
  not contain is not returned; a persona with a list of dimensions gets the
  columns on its list. When none of the columns is in the caller's persona
  model the request faults with a message that says so and names no column.
  The measure's value is governed by the persona's list of measures.
- `RETURN` narrows and orders those columns; it cannot add one. A column it
  names that is not among them faults the request.
- `MAXROWS` is the requested row limit. A trimmed result warns with the
  number of rows in the page returned by the query router.

### Warnings

A notice that accompanies a successful result (a capped member list, a
drill-through row limit) is the last child of the result `root`:
`<Messages xmlns="urn:schemas-microsoft-com:xml-analysis:exception">` holding
one `<Warning WarningCode Description Source HelpFile/>` per notice.

### Ranked sets

For TopCount and BottomCount over an implicit member population, ties at the
cut are ordered by ascending member keys in the ranked grain. A set with
explicit order keeps that order among tied values. Inner-field value filters
can rank children of up to `gateway.xmla_ranked_parent_limit` parent members per
Execute (64 by default). If the limit is exceeded, narrow the outer field and retry.

### Empty axes and subselects

A literal empty axis (`{}`) in any nested subselect restricts its cube to an
empty population. The gateway retains that restriction in the model query;
the governed measure owner returns its result. Omitting an axis does not add
this restriction. An explicitly empty outer axis instead has no cell
coordinates.

### Calculated measures (`WITH MEMBER [Measures]...`)

Axis layout and aggregate population remain separate through recursive
calculation contexts. Splitting an All/detail axis preserves every fixed
coordinate of an axis percentage. Relative navigation uses complete member
paths across parent boundaries while retaining independent coordinates.

- A calculated measure may combine measures and numbers with `+ - * /`, `IIF`,
  `IsEmpty`, `Round`, `Abs` and `CoalesceEmpty`. These are evaluated on the
  values the query returned.
- A formula over measures that cannot be evaluated returns the fault
  "Unsupported MDX calculated expression"; it never returns a blank column.
- A result may be text: a quoted text as the whole formula or as a result of
  `IIF` (`IIF([Measures].[A] > 0, "ok", "check")`). The cell carries the text
  (`xsd:string`). Arithmetic on a quoted text is refused. In a comparison with
  a text, an empty operand is the empty string.
- Member-context forms: a measure divided by its (All) total, its parent total
  or its row or column total; a measure minus its parent total or minus a
  named, previous or next member; Rank and running total of the current member
  within its level; Index. Any of these may be wrapped in the scalar functions
  above, including `IIF(IsEmpty(m), NULL, ...)`. Other forms are refused with a
  message that lists the supported ones.
- Rank, running total, percent of parent and relative differences on a
  multi-level hierarchy apply to the level the pivot shows; a running total and
  a relative difference follow the hierarchy's member order.
- Rank and running total over `CurrentMember.Level.Members` read the complete
  governed level even when the report displays only selected members. Ancestor
  keys identify members; independent hierarchies partition their calculation.
  All is evaluated at its own level, separately from the data levels.
  The ordered member domain retains members with no facts under an independent
  slicer; missing values stay empty. Referencing the calculation through another
  calculated measure preserves this same context. Unused declarations add no
  peer queries.
- Member restoration uses the fact group that the router selected for the
  original answer when it reports one. The follow-up independently binds for
  the same caller and must return complete members from the same deployment
  and fact group.
- Every auxiliary calculation context reads the transitive model operands of
  the selected workbook measures, then evaluates their reachable definitions
  with the same dependency order as the displayed cells. Rank, running total,
  Index and member references can consume another workbook measure. Unused
  statement and session definitions add no reference queries.
- A contextual operand carries its own member coordinate and grain through
  the same calculation-context planner as displayed cells. Its reference,
  denominator and peer inputs are completed at that coordinate, including
  nested calculations. The original report population stays separate from
  the current coordinate. Parent and All references replace the corresponding
  child selection; independent coordinates and the authored subcube remain
  in force. A share of, or a difference from, the All member uses the total of
  the whole field: only the slicer (`WHERE`) and a subselect narrow that total.
  A written list, `Head`, `Tail`, `Filter` or `TopCount` on an axis does not.
  A parent, a named member, a member reached with `PrevMember`, `NextMember`,
  `Lag` or `Lead`, and the peers of a rank, a running total or an index
  replace what the slicer selects through their own hierarchy. A slicer on
  another field stays, also when that field uses the column of a level. In the
  same way, a field on an axis is not the hierarchy that has its column as a
  level: it keeps its member, and a hierarchy that is not on the report stands
  at its All member. The All member has no parent: a share of it is empty, and
  a difference from it is the value itself, as in MDX. The parent of a member
  that only the slicer names, and a slicer whose tuples tie the hierarchy to
  another field of the same column, are refused.
  A refusal for a required input returns a SOAP fault without a
  cellset. A calculated-member re-query that cannot resolve a reference or
  obtain complete inputs returns a calculation fault with safe retry guidance.
  Expired authentication returns HTTP 401 with the Basic challenge. A
  governed access denial returns HTTP 403 with the sanitised refusal reason.
  A returned empty source cell or a measure explicitly undefined at the
  requested grain follows ordinary MDX empty arithmetic.
- Year-to-date and other period totals are model period measures; a gateway
  formula such as `Sum(PeriodsToDate(...))` is refused and points to them.
- **Empty values follow Microsoft's MDX rules.** A calculated member a client writes in MDX is evaluated by the
  rules of MDX, as Microsoft documents them ("Working with Empty Values", MDX
  reference). The rule and its reasons are in
  `docs/architecture/architecture_cross-cutting-contracts.md`, "Empty and NULL
  values follow the language of the expression".
  - Arithmetic (`+`, `-`, `*`, `/`): an empty operand is treated as zero when
    the other operand is not empty. When both operands are empty the result is
    empty. So `9 + empty = 9`, `9 - empty = 9`, `empty - 9 = -9`,
    `9 * empty = 0`, `empty / 9 = 0`, `empty + empty = empty`.
  - Comparison (`=`, `<>`, `<`, `>`, `<=`, `>=`): an empty operand is treated
    as zero. `IIF([Measures].[A] > 0, ...)` takes the false branch for an
    empty A, and `[Measures].[A] = 0` is true for an empty A.
  - `IsEmpty` is true only for an empty value and false for zero.
    `CoalesceEmpty([Measures].[A], 0)` gives 0 for an empty A.
  - Division by an empty or zero divisor returns an empty value. Microsoft's
    page states no result for this case; Tessallite returns blank rather than
    an error marker.
  - A unary minus, `Round` and `Abs` of an empty value are empty: they have one
    operand, and it is empty.
  - An empty result cell is omitted from `CellData`; Excel shows it blank.
  - Model measures, calculated fields and KPI expressions are evaluated by the
    source in SQL and keep SQL NULL rules; this section does not apply to them.
- Subtraction from a named, previous or next member uses the same arithmetic
  owner as scalar subtraction. A nonexistent predecessor is empty. Relative
  position requires the complete governed member sequence; conflicting values
  for one reference member remain unknown and produce a blank.
- A running total stays empty until its first numeric value, then carries that
  total through empty members. Three-argument numeric `Rank` compares empty as
  zero and gives tied values the same rank. Two-argument `Rank` returns the
  member's ordinal position in its set.

### Session calculated members (`CREATE SESSION MEMBER`, `DROP MEMBER`)

An Aggregate member on an axis keeps its group identity when WHERE names an
independent measure. Slicer reduction applies only to members actually referenced
by the slicer; moving the measure into WHERE does not expand an axis group.

Excel's MDX Calculated Measure and MDX Calculated Member define a member once
per session and then use it by name:

```
CREATE SESSION MEMBER [cube].[Measures].[Net] AS
    [Measures].[a] - [Measures].[b], FORMAT_STRING = "#,##0.00"
DROP MEMBER [cube].[Measures].[Net]
```

- `CREATE [SESSION] [CALCULATED] MEMBER` stores the definition with the XMLA
  session, per catalog. The cube qualifier (`[cube].` or `CURRENTCUBE.`) is
  optional. Creating a name again replaces its formula. The statement needs a
  session; without one it is refused.
- A later statement of the same session that names the member is evaluated as
  if it declared the member itself with `WITH MEMBER`: the same formulas are
  supported, by the same rules (including the empty-value rule), and a formula
  that cannot be evaluated is refused when a query uses it. A member the
  statement declares itself wins over a session member of the same name.
- `AddCalculatedMembers` lists the session's `Aggregate` members of a field
  behind the other members of that field, below each member of the fields
  outside it. A total of another field is the member's own value at that total.
  A measure that adds up is added from the cells of the same total level. Every
  other measure comes from the query router, one grouped statement for each
  member, measure and total level. A blank member of the other field is a member
  and never its total.
- A rank, a difference or a share of parent over another field has no value for
  such a member: the cell is empty, or the statement is refused.
- A session calculated measure is listed for its session only:
  `MDSCHEMA_MEMBERS` (`MEMBER_TYPE` 4) and `MDSCHEMA_MEASURES`
  (`MEASURE_AGGREGATOR` 127, the formula in `EXPRESSION`).
- `DROP MEMBER` removes it; dropping a member that does not exist succeeds.
- `gateway.xmla_session_calculated_member_limit` (default 200) limits the
  calculated members of one session, all catalogues together. A `CREATE` beyond
  it is refused with a client fault; replacing a member takes no further place.
  The check and the change run under the session lock.
- The definitions end with the session. Excel creates them again in each new
  session from the workbook.

### Private grouping views (`CREATE SESSION CUBE`)

The structured declaration is stored in the admitted XMLA session by
`session_cubes`. It describes a view over its declared source catalogue; it is
not a model, a permission grant or a second query path. Its name must differ
from the source catalogue name. Reusing a view name replaces that definition.
`gateway.xmla_session_private_view_limit` limits new private VIEW entries per
connection; its default 0 means unlimited. A positive limit is enforced under
the existing session lock, and replacement consumes no extra slot. This setting
changes no row, member, coordinate or query-work ceiling.

Discover and Execute rebind the declaration over the caller's current deployed
persona model. Removed or unavailable fields refuse reuse; stored definitions
cannot preserve old access. Private views are discoverable and executable only
in their admitted session, within their declared source catalogue. A different
session cannot fall back from an unknown private view to the connected model.

`session_cube_query` sends every group union to the governed query router at
its required grain. AVG, distinct counts and other non-additive measures are
never added from member cells. At a grouping level, every source member outside
the declared groups sits under one member per parent, captioned by
`gateway.xmla_grouping_other_caption` (default `Other`); it is queried as one
union, like a group. Excel labels every non-group member of a grouping level
"Other" whatever the caption, so one such member gives one "Other" row.
Per-hierarchy unions are combined only for
rectangular selections; correlated tuple alternatives retain their exact OR
conditions. Existing source-population and grouped-query work budgets still
refuse unsupported or excessive shapes. Top/Bottom-N, LIMIT and OFFSET on a
private grouped view are refused explicitly; a group named like the member that
holds the ungrouped items is also refused.

Definitions end with EndSession, session invalidation or expiry. A workbook
reconnecting in a new session must redeclare its private views. This protocol
contract does not certify Excel's Group/drill/save/full-exit/reopen/Ungroup
lifecycle; native acceptance is recorded by the existing Excel harness.

### Custom groups (`Aggregate({members})` members on a dimension)

- Several custom groups of one field can be selected together; each is one
  member of the reply with the value of its own members. A plain member beside
  a group in the same set is refused.
- `Aggregate({members}, [Measures].[X])` gives the group's value of measure X in
  the X column: the governed value for an average, a distinct count or a
  balance, the total otherwise. Other measure columns keep their own values.
  An expression of X as the second argument is added up member by member, which
  is only valid, and only accepted, when X is a plain total.
- A custom group over members of a lower hierarchy level (members written with
  their parents' keys, for example `[Time].[Calendar].[Month].&[2025]&[1]`)
  follows the data top down. Each member is
  identified by its whole path, so equal captions under different parents stay
  with their own parent. When the parent level is also on the axis, the group
  appears under each parent with that parent's members only; without it, one
  group row covers all its members. The query is restricted to each member's
  path, and an average or distinct count is re-queried with the same per-member
  conditions. The members must belong to one level of a declared hierarchy;
  otherwise the group is refused with the reason.

An unrestricted `MDSCHEMA_MEMBERS` request is structural. It returns measures
and the synthetic All member for each visible field, but it does not execute a
distinct-value query for every field. A hierarchy, level, or member restriction
identifies the one field whose governed distinct members are needed. A
`DIMENSION_UNIQUE_NAME` restriction triggers member loading only when it names
one field; the `[Dimensions]`, `[Hierarchies]`, and `[Time]` containing nodes
remain structural. This keeps member values available for filter and expand
operations without transferring high-cardinality fields during cube discovery.

The shared member-name producer in `dax/member_uname.py` owns this choice. Plain
axes, subtotal axes, slicers, existing-axis tuples, and `MDSCHEMA_MEMBERS` call
that producer rather than choosing independent wire grammars (Bug-9789).

### Native Excel All-member and rollup contract (D6)

For Excel, hierarchy discovery and Execute publish the same synthetic All
identity. A live A/B against the same checkout disproved the prior omission:
Save failed in both images, while the omission made Excel lose the server grand
total. The supported contract therefore advertises `ALL_MEMBER`, keeps it equal
to `DEFAULT_MEMBER`, and returns that identity only for source rows whose
requested grain is All. The paired native-All profile uses the display name for
the hidden All level of a standalone flat attribute and a distinct data-level
caption; other hierarchies retain their declared level captions.

The synthetic All member is a hierarchy root. `PARENT_UNIQUE_NAME` is NULL, not
an empty string: `MDSCHEMA_MEMBERS` omits the optional parent element, while an
Execute axis that declares the property emits
`<PARENT_UNIQUE_NAME xsi:nil="true"/>`. Regular members name the synthetic All
member or their actual ancestor; their `PARENT_COUNT` is 1 when that parent is
non-null and 0 for a true root. This distinction is part of the PivotCache
identity contract, not a presentation choice.

Workbook persistence also depends on one byte-identical regular-member identity
across discovery and Execute. `MEMBER_ORDINAL` is part of that identity and is
scoped to the member's level, not the whole hierarchy: the sole member of the
hidden All level has ordinal zero, and the first member of the visible data
level independently has ordinal zero. Subtotal axes must retain those per-level
ordinals even when All and regular members share one tuple stream. Workbook
persistence also depends on rejecting a failed required grain before Excel
receives a partial cube. A dimension-only field-add request has no measure
to query at the grand-total grain, so the gateway emits its one structural All
tuple without inventing source SQL.
For stacked flat row fields, Execute returns only the nested-prefix tree Excel
requested: detail rows, each visible inner-field subtotal, each visible outer-
field subtotal, and the grand total -- never a Cartesian subtotal cube. AVG and
other non-composable values come from their exact source grain; the gateway
does not fold leaf averages. If any required grain fails, Execute returns one
SOAP fault and no partial cube (Bugs 9244, 9789, 9837). A measure the
query-router reports as having no value at a grain is not a failed grain; see
"A measure with no value at a grain".

`TESSALLITE_XMLA_ALL_MEMBER=false` and
`TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL=true` remain explicit diagnostic or
emergency containment controls. Neither is the supported Excel contract or an
accepted persistence fix.

### Native KPI eligibility contract (D6)

The model service admits a published KPI by probing whether its evaluation
statements bind over the caller's persona model through the query router.
`MDSCHEMA_KPIS` advertises the admitted KPIs whose `KPI_VALUE` resolves to an
executable `[Measures]` member. Discover and Execute use the same governed
catalogue. Static goals,
governed statuses and trends use reserved KPI-ID-based measure identities.
`MDSCHEMA_MEASURES` lists these as invisible measures, and
`MDSCHEMA_MEMBERS` resolves the same identities. Discover omits a reserved
identity that collides with a model measure, and Execute refuses the
reference. A KPI without a verdict basis publishes an empty `KPI_STATUS`.

Saved 2.0 Goal and Status addresses require a verified publication record
for the connected catalogue. An address with missing or conflicting evidence
returns a refresh-and-reselect error. Ordinary measures ending in ` Goal`
or ` Status` keep their captions and use a distinct measure-ID address across
Discover and Execute.

KPI member functions resolve the exact published `KPI_NAME` in the caller's
catalogue. Outer slicers and nested subselects contribute to the same report
population. The gateway sends representable selections to governed batch
evaluation and refuses selections the batch API cannot express. A trend is
empty when the evaluator has no comparable history.

### Power BI / Tabular surface (Bug-5430, Bug-10554)

Power BI's Analysis Services connector reads the model as a Tabular model. A
Tessallite model is ONE table named after the model's display name (owner
ruling, `docs/questions/questions_group-28-integrations.md` answer 10): every
dimension is a typed column, measures and hierarchies sit in that table, and
there are no relationships, because the query router resolves the joins.
Field membership is the persona's governed surface, as for `MDSCHEMA_*`.

- `DISCOVER_CSDL_METADATA` answers one row whose `METADATA` cell holds the CSDL
  document (escaped text): an entity with a hidden row-number key, a property
  per column (`Caption` is the display name, `ReferenceName` the name DAX uses)
  and per measure (`bi:Measure`, format string), hierarchies and display
  folders. Hierarchy descriptions and folder membership appear in CSDL and
  the hierarchy DMV. A column sharing a measure's name receives a distinct
  Tabular name with a `(Column)` suffix. DAX resolves that name to the same
  governed dimension. `bi:ModelCapabilities` lists the DAX features the gateway answers
  (`src/dax/tabular_model_config.json`), so Power BI does not use the others.
  Numeric dimension columns carry `DefaultAggregateFunction="None"`: a
  dimension is never summed by the client.
- `$SYSTEM.TMSCHEMA_*` DMVs arrive as `Execute` statements and are answered
  before MDX translation. `MODEL`, `TABLES`, `COLUMNS`, `MEASURES`,
  `HIERARCHIES`, `LEVELS` and `PARTITIONS` describe the same table with the
  same object ids as the CSDL; `RELATIONSHIPS`, `ROLES`, `PERSPECTIVES` and any
  other table are empty. Column lists and types are those of the Analysis
  Services engine shipped with Power BI Desktop. `TMSCHEMA_MODEL` sets
  `DiscourageImplicitMeasures`.
- Column declarations use the same source connector rules as the JDBC
  catalogue. Integers and numeric columns declared with scale zero or below
  use Int64. A returned
  member outside signed 64-bit range faults the DAX rowset. Floating and
  fractional numeric columns are Double, dates and timestamps are DateTime,
  booleans are Boolean, and binary columns are Binary. For example, a SQL
  Server `TIMESTAMP` is a binary row version and a Snowflake `BIGINT` has
  decimal precision 38. Other types are String. Measures share the same
  cell types as MDX discovery and execution. Counts and whole-number
  SUM/MIN/MAX are Int64, type-preserving money aggregations use Currency,
  MIN/MAX of text are String, and other numeric measures are Double. XMLA
  money formats use the currency setting of the deployed model version.
  A hierarchy level keyed by no dimension of its own is a hidden column
  under the level's name.
- `DAX EVALUATE` is answered with a tabular rowset, not an MDX cell set: one
  column per output, `sql:field` `Table[Column]` for a model column and
  `[Label]` for a named expression, element names encoded as
  `XmlConvert.EncodeLocalName` does, blank cells omitted, the schema kept for an
  empty answer. Exact numeric member keys retain their identity through
  grouping, filtering and `START AT` pagination. Binary cells are base64.
  A rowset that would round an exact key in a Double column returns a client fault.
- DAX is planned by the gateway's one DAX translator
  (`docs/architecture/architecture_dax-translation.md`): the query shapes
  Power BI writes (`DEFINE`/`VAR`, `SUMMARIZECOLUMNS`, `ROLLUPADDISSUBTOTAL`,
  `TOPN`, `VALUES`, `TREATAS`, `FILTER`, `KEEPFILTERS`, value and top-N
  filters, `ORDER BY`, `START AT`) become plain SQL statements over the persona
  model, one per subtotal grain and filter context, each run by the query
  router with the caller's persona. Measures written in the query
  (`DEFINE MEASURE`, `CALCULATE`, `ALL`, `REMOVEFILTERS`, `DIVIDE`) are
  computed by the gateway from those governed values by DAX's blank rules
  (owner answer 11). The query router accepts SQL only.
- Whole-table filter removal (`ALL`, `REMOVEFILTERS`, `ALLSELECTED`) accepts
  the model table. A hierarchy name is refused with a request to name its
  level columns; ordinary hierarchy-qualified column references remain valid.
  Time functions require the requested date's transported physical-column or
  UDA identity to match the selected variant's declared date identity. A
  missing or different identity is refused before execution.
- A DAX statement the translator cannot read, or a shape it does not answer,
  is refused with the reason; it is never read as MDX, and no part of it is
  dropped. A router result cut short by its row limit is refused too.
- DAX resource limits live in `tabular_model_config.json`, under `dax`:
  `max_governed_statements` (64 planned statements for the complete request,
  including every EVALUATE, pending filter and table/scalar dependency),
  `max_parallel_statements` (4 active statements), and `max_filter_values`
  (10000 membership values). Admission precedes all governed reads and
  conservatively includes planned conditional branches. Rollup enumeration is
  bounded too. Membership queries read at most cap+1 rows per statement; an
  overflowing input refuses the answer before later filtering can conceal the
  cut. Existing TOPN limits are retained when smaller. No partial membership
  list is returned as complete.
- If the model cannot be found in the caller's model list, these requests
  answer the retryable metadata fault rather than another table name.

Reference answers and the scripts that captured them:
`work/issue-group-28-evidence/p2p3-reference/`; tests:
`tests/test_tabular_surface.py`.

### Response compression and Cancel (Bug-5436b)

- **Compression:** when the client advertises `Accept-Encoding: gzip` or
  `deflate`, SOAP responses over ~512 bytes are compressed and tagged with
  `Content-Encoding` (and `Vary: Accept-Encoding`). Identity is used otherwise.
- **`<Cancel>`:** an `Execute` whose `Command` is `<Cancel>` is acknowledged with
  an empty-success `ExecuteResponse`. Tessallite runs each Execute synchronously
  to completion (no long-running cancellable server-side cursor), so the
  acknowledgement is the conformant minimal behaviour.

## Tenant-qualified endpoint

The compatibility URL `/api/v1/xmla/{tenant_slug}` is available for Power BI
and API clients. The authenticated session must belong to the workspace in the
URL. A `Catalog` on that endpoint still selects a model view in that workspace.

## Authentication

The gateway exchanges HTTP Basic credentials through the model service.
It also accepts a valid bearer token or resumes an admitted XMLA session.
The session and tenant are validated before model discovery or execution.

### Auth Headers

**Required on 401 response**:
```http
WWW-Authenticate: Basic realm="Analysis Services"
```

**Basic alone by default**: only `Basic` is advertised. When XMLA Windows sign-in is switched on, `Negotiate` and `NTLM` are advertised next to it for Power BI; a Windows attempt that cannot succeed is answered with the `Basic` challenge alone, so Excel continues with Basic. See `docs/architecture/architecture_xmla-windows-sign-in.md`.

**EffectiveUserName**: accepted only on a Windows sign-in from one of the tenant's delegating accounts (checked by the model service). A request that carries it with Basic or Bearer credentials is answered `403`.

### Connection Bursts and Authority Failures

The gateway coalesces equivalent password sign-ins and metadata misses within
one process. Metadata sharing is limited to the same principal and model
scope. Failed or degraded metadata results are excluded from the cache. The
gateway validates the session with the model service on each request.

## Response Formats

### DISCOVER_DATASOURCES Response

```xml
<row>
  <DataSourceName>Tessallite</DataSourceName>
  <DataSourceDescription>Tessallite Semantic Aggregation Layer</DataSourceDescription>
  <URL>https://gateway.example.com:8080/api/v1/xmla/</URL>
  <DataSourceInfo>-</DataSourceInfo>
  <ProviderName>Tessallite</ProviderName>
  <ProviderType>MDP</ProviderType>
  <ProviderType>TDP</ProviderType>
  <AuthenticationMode>Authenticated</AuthenticationMode>
</row>
```

### MDSCHEMA_CATALOGS Response

`CATALOG_NAME` joins the tenant, project and model slugs with `__`.
Persona and fact-group views append the applicable slugs, in that order.
`MDSCHEMA_CUBES` publishes the same name in `CUBE_NAME`.

| View | Catalogue and cube name example |
|------|---------------------------------|
| Base model | `acme__alpha__sales` |
| Persona | `acme__alpha__sales__analyst` |
| Fact group | `acme__alpha__sales__orders` |
| Persona and fact group | `acme__alpha__sales__analyst__orders` |

The resolver compares the qualified name case-insensitively with the names it
builds for accessible deployed views. Slugs can contain `__`, so an ambiguous
name returns a SOAP fault. A model UUID selects the base view of an accessible
deployed model without an explicit persona or fact-group override.

Reconnect workbooks that use a bare model slug, display name or legacy
`<model>_<persona>` name with the qualified name from catalogue discovery.
A qualified persona or fact-group name must match the complete view.

## Session Management

### Session Lifecycle

1. **BeginSession**: the authenticated request creates a SessionId in the SOAP header.
2. **Subsequent requests**: the client echoes that SessionId; both XMLA entry routes admit it through the existing session/authentication owner.
3. **Token refresh**: the session records the tenant and immutable account ID at sign-in. After current validation, a token for that same account retains the definitions even when the account's email changes. A different tenant or account receives HTTP 403. Stateful requests without a valid account ID receive HTTP 401.
4. **EndSession**: after successful authentication, either entry route removes the admitted session and all its private/calculated definitions, including a header-only EndSession request. The reply names no session (no Session header): Excel sends EndSession right after a refused statement, and a reply naming the ended session makes Excel drop the server's message of that refusal.
5. **Expiry/invalidation**: an expired, invalid or revoked token produces HTTP 401. The gateway removes it only if the session holds that token. The session keeps its owner, calculated members and private views, and its owner's next sign-in on the same SessionId resumes them. EndSession, idle expiry and the per-account session limit end the session.
6. **Per-user limit**: `gateway.xmla_sessions_per_user_limit` (default 50) bounds the sessions of one account within its tenant. A new session beyond it ends that account's least recently used session.

### Session Cache

- Owner: `session_store.py`, one in-memory cache and lock in a single gateway process. Multiple gateway replicas require an approved shared-store topology; this cache does not provide it.
- Recovery path: `xmla.session_store_path`, with `XMLA_SESSION_CACHE_PATH` available as a test/runtime override. The stored JSON payload is Fernet-encrypted with the protected credential-encryption key, with file mode 0600. Without a usable key the file holds no token, and a token is read back only from an encrypted file: after a restart such sessions keep their state and sign in again.
- Value: token, owning tenant and account ID, last-use timestamp and JSON state holding calculated members and private cube/view definitions. State grants no rows, fields or authority.
- Persistence: changes to the cache, including removal of recovered plaintext tokens, mark it for an atomic rewrite. A background task flushes every 60 seconds. Graceful shutdown also flushes. Failed writes remain pending. The protected rotation-aware credential owner supplies encryption keys.
- Lifetime: `xmla.session_ttl_seconds` controls idle expiry. Startup and flush prune expired entries. Recovery keeps an older session only when its signed token verifies the original tenant and account ID. The signature can establish ownership after token expiry. Every request still requires current authentication.

When a resumed session reaches the session authority, a temporary authority
failure returns HTTP `503` with a `Retry-After` header and retains the XMLA
session. An invalid or revoked credential remains HTTP `401` and drops the
session's token only (step 5 above).

### Request size

`XMLA_MAX_REQUEST_BYTES` (default 10 MiB) is the largest XMLA request body. The
sign-in middleware applies it first, before it or the handler reads the body: a
declared `Content-Length` over the limit is refused unread with HTTP 413, and a
body without one is read only up to the limit.

## Error Handling

### Metadata fault over HTTP 200

An unavailable required catalogue/member result is an explicit SOAP Fault with
`Error/@Description` and `Retry-After: 1`, sent over HTTP 200. MSOLAP stalled on
the former 503 metadata response. A controlled native Excel comparison with
200 returned a source error promptly and recovered the same workbook after
restoration. HTTP success alone does not imply a valid XMLA rowset; consumers
must inspect SOAP faults. No partial catalogue is returned. The exact native
metadata-specific dialog wording remains under verification (Bug-10252).

Unavailable saved sets, KPIs, Named Queries and explicitly requested model
information measures follow this retry contract. A successful empty catalogue
or an unset information value can still be returned.

### 400 Bad Request

- Invalid XML format
- Missing required elements
- Invalid request type

### 401 Unauthorized

- Missing or invalid Authorization header
- Invalid credentials
- Session not found in cache

Invalid or revoked authentication also returns `401` and clears the resumed
session.

### 503 Service Unavailable

- Temporary session-authority failure
- `Retry-After` tells the client when to retry
- The resumed XMLA session is retained

### Server faults

Unexpected failures return a SOAP fault over HTTP 200 with a reference that
identifies the failure in the gateway log. A downstream authentication refusal
uses an HTTP 401 SOAP fault with the Basic challenge. Model-access refusals carry
the governed service's reason.

## Development body capture

`src/dax/xmla_capture.py` can capture request bodies as received and response
bodies after the final wire-name rewrite, before compression. Captures may
contain query text and returned data. Capture is disabled by default and
requires the explicit development posture on a POSIX gateway filesystem.
Supply these values through the development gateway's environment (from its
own `.env`); never enable them on a licensed deployment:

```dotenv
TESSALLITE_DEV_UNLIMITED=true
DEBUG_XMLA_CAPTURE_DIR=/private/development/xmla-captures
DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES=1048576
DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES=16777216
```

The two byte limits are required positive integers; the file limit cannot
exceed the total limit. A body over the file limit is skipped whole. The
directory is private (`0700`) and capture files are private (`0600`), including
older captures on the next write. Use a dedicated directory: retention manages
the helper's original and current capture filenames only. Older captures are
removed first to fit the total byte limit; an older file exceeding the current
file limit is removed. Empty legacy files count as one byte toward retention.
No query body is logged in a warning.

Threads and gateway processes sharing the directory share its nonblocking
filesystem lock and budget. Lock contention or any filesystem error skips
capture without failing the query or waiting for another capture. Directory symlinks and linked
capture files are refused. The operating system releases the lock when a
process exits; no lock file or background cleanup service is used. Capture is
refused on platforms without the POSIX modes and directory-lock guarantees.

## Testing

The gateway's `tests/test_excel_flow.py` covers the connection handshake and
catalogue discovery. For a manual check, use the published TLS URL and send
`MDSCHEMA_CATALOGS` with an empty property and restriction list. Then send
`MDSCHEMA_CUBES` with a `Catalog` copied from the response. With Basic
authentication, pass only your sign-in name to curl's `--user` option so curl
prompts for the credential. Check the SOAP body for faults even on HTTP success.

## References

- [Microsoft XMLA for Analysis Specification](https://learn.microsoft.com/en-us/analysis-services/xmla/xml-for-analysis-xmla-reference)
- [Excel Data Connection Wizard Requirements](https://support.microsoft.com/en-us/office/connect-to-an-analysis-services-database-9a9c3e90-3c2b-4b1b-8d24-2c3e3b4f7e6)
- [SSAS Provider Behavior](https://learn.microsoft.com/en-us/analysis-services/client-libraries-md?)


## Whole-number cell range

Whole-number SUM, MIN and MAX measures use the referenced source column's type
from model-service metadata (`source_column_data_type`), including the deployed
snapshot's column type. A default-created measure's `data_type: numeric` does
not override a BIGINT input: Discover advertises DBTYPE_I8 and Execute writes
exact `xsd:long` values. Decimal inputs and AVG remain Double; calculated and
time-variant measures retain their existing result-type rules.

Whole-number measures advertise BigInt and emit exact `xsd:long` values within
the signed 64-bit range. A returned value outside that range, or a value that
is not a finite whole number, emits an XMLA cell error with its ordinal. The
statement can still return other cells. The gateway never changes such a cell
to `xsd:double` or silently rounds it to fit.

## Limits

`NonEmpty` is refused, on an axis and in a named set, when its first set lists
members of several levels of a hierarchy, such as the All member beside members,
and its second set names a member of the same hierarchy.

`TopCount` and `BottomCount` on an axis do not rank a list of members or a
`NonEmpty`. `Head(Order(<set>, <measure>, BDESC), <count>)` does.

Plain fields of one source table do not shorten each other's member lists: with
a filter on one country, a city field still lists every city, with empty cells
for those outside that country.
