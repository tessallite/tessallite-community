/**
 * Tree-sitter grammar for MDX (Multidimensional Expressions).
 *
 * Structural parser — captures WITH MEMBER/SET, SELECT ... ON axis,
 * FROM [cube], WHERE (tuple), and DIMENSION PROPERTIES.
 * Axis and calc-body expressions have structured nodes for parser-backed
 * extraction. The grammar is PERMISSIVE inside expressions (operators, parens,
 * sets, function calls, member access, comments, single-quoted bodies) so VALID
 * SSAS MDX never sets root.has_error —
 * the XMLA Execute admission gate (xmla_server._parse_mdx_for_execute) fails
 * closed on has_error, so a false positive would refuse a valid Excel/Power BI
 * query. The structural skeleton (SELECT/axis/ON/FROM cube/WHERE) stays strict
 * so genuinely malformed MDX still errors.
 *
 * REGENERATION: the committed src/parser.c MUST stay ABI 14 to load with the runtime `tree_sitter`
 * 0.21.3. Regenerate with the pinned CLI and the explicit ABI flag:
 *
 *     cd tessallite/services/gateway/src/dax/grammars/tree-sitter-mdx
 *     npm install                              # tree-sitter-cli 0.26.8 (pinned)
 *     ./node_modules/.bin/tree-sitter generate --abi 14
 *
 * The default (ABI 15) will NOT load with the 0.21.3 runtime.
 */
module.exports = grammar({
  name: "mdx",

  // Whitespace and comments are ignored between tokens. The committed grammar
  // had no comment rule, so ANY SSAS comment (// -- /* */) previously set
  // root.has_error on an otherwise valid statement.
  extras: $ => [/\s+/, $.comment],

  word: $ => $.identifier,

  conflicts: $ => [],

  rules: {
    source_file: $ => choice(
      $.refresh_cube_statement,
      $.create_session_cube_statement,
      $.drop_session_cube_statement,
      $.create_member_statement,
      $.drop_member_statement,
      $.drillthrough_statement,
      $.mdx_statement,
    ),

    // XMLA DDL handshake. The gateway acknowledges this command without
    // resolving a model; its parser-owned shape keeps dispatch out of regexes.
    refresh_cube_statement: $ => seq(
      ci("REFRESH"),
      ci("CUBE"),
      optional(choice($.bracket_name, $.identifier)),
    ),

    // Excel item grouping declares a private view of the source cube. Its
    // source/alias/group associations are syntax, not names to infer later.
    create_session_cube_statement: $ => seq(
      ci("CREATE"), ci("SESSION"), ci("CUBE"),
      field("name", choice($.bracket_name, $.identifier)),
      ci("FROM"), commaSep1(field("source", $.dotted_ref)),
      "(", commaSep1(choice($.session_cube_measure, $.session_cube_dimension)), ")",
      optional(";"),
    ),

    // Excel drops its private view before it creates the next one, for
    // example to add a second group; a refused DROP abandons that Group.
    drop_session_cube_statement: $ => seq(
      ci("DROP"), ci("SESSION"), ci("CUBE"),
      field("name", choice($.bracket_name, $.identifier)),
      optional(";"),
    ),

    session_cube_measure: $ => seq(
      ci("MEASURE"), field("source", $.dotted_ref),
      optional(field("hidden", $.session_cube_hidden)),
      optional(seq(ci("AS"), field("alias", choice($.dotted_ref, $.identifier)))),
    ),

    session_cube_dimension: $ => seq(
      ci("DIMENSION"), field("source", $.dotted_ref),
      optional(field("not_related", $.session_cube_not_related)),
      optional(field("hidden", $.session_cube_hidden)),
      optional(seq(ci("AS"), field("alias", choice($.dotted_ref, $.identifier)))),
      optional(seq(ci("FROM"), field("from", choice($.dotted_ref, $.identifier)))),
      optional($.session_cube_dimension_content),
    ),

    session_cube_dimension_content: $ => seq(
      "(", commaSep1(choice(
        $.session_cube_level, $.session_cube_group, $.session_cube_member,
        $.session_cube_default_member,
      )), ")",
    ),

    session_cube_level: $ => seq(
      ci("LEVEL"), field("name", $.dotted_ref),
      optional(field("grouping", $.session_cube_grouping)),
      optional(seq(ci("AS"), field("alias", choice($.dotted_ref, $.identifier)))),
      optional(choice(
        field("no_properties", $.session_cube_no_properties),
        seq("(", commaSep1($.session_cube_property), ")"),
      )),
    ),

    session_cube_property: $ => seq(ci("PROPERTY"), field("name", $.dotted_ref)),

    session_cube_hidden: $ => ci("HIDDEN"),
    session_cube_not_related: $ => ci("NOT_RELATED_TO_FACTS"),
    session_cube_grouping: $ => ci("GROUPING"),
    session_cube_no_properties: $ => ci("NO_PROPERTIES"),

    session_cube_group: $ => seq(
      ci("GROUP"), field("name", $.dotted_ref),
      "(", commaSep1(choice($.session_cube_group, $.session_cube_member)), ")",
    ),

    session_cube_member: $ => seq(ci("MEMBER"), field("name", $.dotted_ref)),

    session_cube_default_member: $ => seq(
      ci("DEFAULT_MEMBER"), ci("AS"), field("expression", $.calc_expression),
    ),

    // Session-scoped calculated member DDL. Excel's MDX Calculated Measure and
    // MDX Calculated Member define the member with this statement before any
    // query uses it (Bug-10936). The definition is the WITH MEMBER definition,
    // so both are read by the same walker.
    create_member_statement: $ => seq(
      ci("CREATE"),
      optional(ci("SESSION")),
      optional(ci("CALCULATED")),
      $.with_member_def,
    ),

    drop_member_statement: $ => seq(
      ci("DROP"),
      ci("MEMBER"),
      commaSep1(field("name", $.dotted_ref)),
    ),

    mdx_statement: $ => seq(
      optional($.with_clause),
      $.select_statement,
    ),

    // ---- DRILLTHROUGH statement ----

    drillthrough_statement: $ => seq(
      ci("DRILLTHROUGH"),
      optional($.maxrows_clause),
      optional($.with_clause),
      $.select_statement,
      optional($.return_clause),
    ),

    maxrows_clause: $ => seq(
      ci("MAXROWS"),
      field("count", $.number),
    ),

    return_clause: $ => seq(
      ci("RETURN"),
      commaSep1($.return_column),
    ),

    return_column: $ => $.dotted_ref,

    // ---- WITH clause ----

    with_clause: $ => seq(
      ci("WITH"),
      repeat1(choice($.with_member_def, $.with_set_def)),
    ),

    with_member_def: $ => seq(
      ci("MEMBER"),
      field("name", choice($.dotted_ref, $.identifier)),
      optional(seq(
        ci("AS"),
        field("expression", $.calc_expression),
      )),
      repeat(seq(",", $.member_property)),
    ),

    // SSAS names a WITH SET / MEMBER with a bracketed name (``[FS]``) OR a bare
    // identifier (``WITH SET FilteredMembers AS ...``). Only the bracketed form
    // parsed before, so every bare-named set set has_error.
    with_set_def: $ => seq(
      ci("SET"),
      field("name", choice($.dotted_ref, $.identifier)),
      ci("AS"),
      field("expression", $.calc_expression),
    ),

    member_property: $ => seq(
      $.identifier,
      "=",
      choice($.string_literal, $.number, $.dotted_ref),
    ),

    // Calculated bodies have a precedence tree so the existing value evaluator
    // reads syntax without splitting or tokenizing source text. Axis expressions
    // keep their separate flat view for the current axis consumers.
    calc_expression: $ => $.calc_comparison_expression,

    calc_comparison_expression: $ => choice(
      $.calc_additive_expression,
      prec.left(0, seq(
        field("left", $.calc_additive_expression),
        field("operator", $.calc_comparison_operator),
        field("right", $.calc_additive_expression),
      )),
    ),

    calc_comparison_operator: $ => choice("=", "<>", "<", ">", "<=", ">=", ci("IS")),

    calc_additive_expression: $ => choice(
      $.calc_multiplicative_expression,
      prec.left(1, seq(
        field("left", $.calc_additive_expression),
        field("operator", choice("+", "-")),
        field("right", $.calc_multiplicative_expression),
      )),
    ),

    calc_multiplicative_expression: $ => choice(
      $.calc_unary_expression,
      prec.left(2, seq(
        field("left", $.calc_multiplicative_expression),
        field("operator", choice("*", "/", "%")),
        field("right", $.calc_unary_expression),
      )),
    ),

    calc_unary_expression: $ => choice(
      $.calc_power_expression,
      prec.right(3, seq(
        field("operator", choice("+", "-")),
        field("operand", $.calc_unary_expression),
      )),
    ),

    calc_power_expression: $ => choice(
      $.calc_primary,
      prec.left(4, seq(
        field("left", $.calc_power_expression),
        field("operator", "^"),
        field("right", $.calc_power_operand),
      )),
    ),

    calc_power_operand: $ => choice(
      $.calc_primary,
      seq(
        field("operator", choice("+", "-")),
        field("operand", $.calc_power_operand),
      ),
    ),

    calc_primary: $ => choice(
      $.calc_ref_call,
      $.dotted_ref,
      $.calc_member_access,
      alias(/\d+(\.\d+)?/, $.number),
      $.string_literal,
      $.identifier,
      $.set_literal,
      $.calc_call,
      $.calc_paren,
    ),

    // A method call on a dotted MDX name is one callee path followed by
    // arguments. Keeping the dotted reference whole avoids splitting its
    // final name component away from ordinary references such as
    // [Measures].[Amount].
    calc_ref_call: $ => prec(2, seq(
      field("callee", $.dotted_ref),
      "(",
      optional(commaSep1(field("argument", $.calc_expression))),
      ")",
    )),

    calc_call: $ => prec(1, seq(
      field("func_name", $.identifier),
      "(",
      optional(commaSep1(field("argument", $.calc_expression))),
      ")",
    )),

    calc_paren: $ => seq(
      "(",
      $.calc_expression,
      repeat(seq(choice(",", ":"), $.calc_expression)),
      ")",
    ),


    // ---- SELECT statement ----

    select_statement: $ => seq(
      field("select_keyword", alias(ci("SELECT"), $.select_keyword)),
      optional($.axis_list),
      field("from_keyword", alias(ci("FROM"), $.from_keyword)),
      $.from_clause,
      optional($.where_clause),
      optional($.cell_properties),
    ),

    // Trailing ``CELL PROPERTIES <prop>, ...`` clause (Excel sends
    // ``CELL PROPERTIES CELL_ORDINAL, VALUE, FORMATTED_VALUE``). Ignored by the
    // walker, but it must be part of the grammar or it sets has_error.
    cell_properties: $ => seq(
      ci("CELL"),
      ci("PROPERTIES"),
      commaSep1(choice($.dotted_ref, $.identifier)),
    ),

    axis_list: $ => seq(
      $.axis_def,
      repeat(seq(",", $.axis_def)),
    ),

    axis_def: $ => seq(
      optional(seq(ci("NON"), ci("EMPTY"))),
      field("body", $.axis_body),
      optional($.dim_properties),
      ci("ON"),
      field("axis_name", $.axis_id),
    ),

    axis_id: $ => choice(ci("COLUMNS"), ci("ROWS"), /[01]/),

    // The axis body is everything between (NON EMPTY)? and (DIMENSION PROPERTIES | ON).
    // We capture it as a sequence of tokens so downstream regex helpers can process it.
    axis_body: $ => repeat1($.axis_token),

    // An axis body token. Includes operators and parenthesised groups so a
    // valid MDX predicate/expression on an axis — Filter(set, Left(x,2) = "US"),
    // a subselect tuple ({...}), Generate/Ascendants, etc. — parses without
    // has_error. The body is still captured as raw text for the regex helpers.
    axis_token: $ => choice(
      $.member_access,
      $.dotted_ref,
      $.set_literal,
      $.func_call,
      $.number,
      $.string_literal,
      $.identifier,
      $.paren_group,
      $.op,
      $.at_param,
    ),

    // Comparison / arithmetic operators usable inside an axis expression
    // (a boolean predicate such as ``Left(x,2) = "US"`` inside Filter()).
    // Comma stays a structural separator, not an operator, to avoid ambiguity.
    op: $ => choice("+", "-", "*", "/", "^", "=", "<>", "<", ">", "<=", ">="),

    // A bare parenthesised group on an axis: a tuple, or the ``({...})`` that a
    // subselect axis wraps its member set in.
    paren_group: $ => seq(
      "(",
      repeat(choice(
        $.axis_token,
        ",",
        ":",
      )),
      ")",
    ),

    // prec(1): an identifier immediately followed by "(" is a function call,
    // not a bare identifier followed by a paren_group.
    func_call: $ => prec(1, seq(
      $.identifier,
      "(",
      repeat(choice(
        $.axis_token,
        ",",
        ":",
      )),
      ")",
    )),

    // Member access after a set, call, or parenthesised expression. These
    // postfix forms are emitted by Excel for set position probes and member
    // captions, for example ``Head(S, 1).Item(0)`` and
    // ``StrToMember("[D].[H].[x]").Name``.
    _member_access_value: $ => choice(
      $.identifier,
      $.func_call,
      $.set_literal,
      $.member_access,
      $.paren_group,
    ),

    // calc_ref_call: ``<hierarchy>.Levels(n).Members`` inside a calculated
    // body or WITH SET, as Excel's Timeline writes its date set (Bug-10924).
    _calc_member_access_value: $ => choice(
      $.identifier,
      $.calc_call,
      $.calc_ref_call,
      $.set_literal,
      $.calc_member_access,
      $.calc_paren,
    ),

    item_access_name: $ => token(prec(2, ci("ITEM"))),
    count_access_name: $ => token(prec(2, ci("COUNT"))),
    name_access_name: $ => token(prec(2, ci("NAME"))),
    caption_access_name: $ => token(prec(2, ci("CAPTION"))),
    unique_name_access_name: $ => token(prec(2, ci("UNIQUENAME"))),
    level_access_name: $ => token(prec(2, ci("LEVEL"))),
    hierarchy_access_name: $ => token(prec(2, ci("HIERARCHY"))),
    properties_access_name: $ => token(prec(2, ci("PROPERTIES"))),
    // ``<hierarchy>.Levels(n).AllMembers`` / ``.Members``: the member set of a
    // level picked by number. Excel's Timeline writes its date set this way
    // (Bug-10924).
    members_access_name: $ => token(prec(2, ci("MEMBERS"))),
    all_members_access_name: $ => token(prec(2, ci("ALLMEMBERS"))),

    member_access: $ => memberAccess($, $._member_access_value),
    calc_member_access: $ => memberAccess($, $._calc_member_access_value),

    set_literal: $ => seq(
      "{",
      repeat(choice(
        $.axis_token,
        ",",
        ":",
      )),
      "}",
    ),

    dim_properties: $ => seq(
      ci("DIMENSION"),
      ci("PROPERTIES"),
      commaSep1(choice($.dotted_ref, $.identifier)),
    ),

    // ---- FROM clause ----

    from_clause: $ => choice(
      $.bracket_name,
      $.subselect,
    ),

    subselect: $ => seq(
      "(",
      $.select_statement,
      ")",
    ),

    // ---- WHERE clause ----

    // The slicer is a parenthesised tuple or, as SSAS also accepts, one bare
    // member reference (``WHERE [Region].[Region].[EMEA]``, Bug-8383).
    where_clause: $ => seq(
      ci("WHERE"),
      choice($.where_tuple, $.dotted_ref),
    ),

    // A WHERE slicer body. Permissive the SAME way axis bodies are — a slicer can
    // be a tuple, a set, a KPI/STRTOSET/STRTOMEMBER function call, an inline @param,
    // an arithmetic expression, or a nested-paren tuple. dotted_ref and set_literal
    // stay DIRECT children so the walker's where-member extraction keeps working
    // for the common single-member/set slicers; the extra shapes parse clean and
    // are read from raw text by the regex helpers. The outer ``(`` ... ``)`` with
    // repeat1 keeps the skeleton strict, so a malformed/empty slicer still errors.
    // Bug-9454: the slicer is a comma-separated list of items, and each item
    // is operands joined by operators (or ``:`` for a range). Meaningless text
    // such as ``(,)``, ``(:)``, ``(* 2)`` or ``(1 2 3)`` is now a parse error
    // and is refused by the admission gate instead of being accepted.
    where_tuple: $ => seq(
      "(",
      $.where_item,
      repeat(seq(",", $.where_item)),
      ")",
    ),

    where_item: $ => seq(
      optional("-"),
      $._where_operand,
      repeat(seq(choice($.op, ":"), optional("-"), $._where_operand)),
    ),

    _where_operand: $ => choice(
      $.dotted_ref,
      $.set_literal,
      $.func_call,
      $.paren_group,
      $.at_param,
      $.number,
      $.string_literal,
    ),

    // ---- Shared primitives ----

    // [Name].[Name].[Name].&[Key] etc.
    // Composite key paths chain WITHOUT a dot between segments
    // (SSAS path-qualified unames, B8 round-3 Bug-1049):
    // [Name].[Name].&[Key0]&[Key1]
    dotted_ref: $ => prec.left(3, seq(
      choice(
        seq(
          $.bracket_name,
          repeat(choice(
            seq(".", choice(
              $.bracket_name,
              $.ampersand_key,
              $.identifier,
            )),
            $.ampersand_key,
          )),
        ),
        seq(
          $.identifier,
          ".",
          choice(
            $.bracket_name,
            $.identifier,
          ),
          repeat(choice(
            seq(".", choice(
              $.bracket_name,
              $.ampersand_key,
              $.identifier,
            )),
            $.ampersand_key,
          )),
        ),
      ),
    )),

    ampersand_key: $ => seq("&", $.bracket_name),

    // A bracketed name. ``]]`` inside the brackets is MDX's escape for a
    // literal ``]`` (``[Revenue]]Total]`` names ``Revenue]Total``), so a name
    // runs to the first ``]`` that is not doubled.
    bracket_name: $ => /\[([^\]]|\]\])*\]/,

    identifier: $ => /[A-Za-z_]\w*/,

    // SSAS inline parameter token: STRTOSET(@Region, CONSTRAINED),
    // STRTOMEMBER(@Year). Without this the ``@`` set has_error.
    at_param: $ => /@[A-Za-z_]\w*/,

    number: $ => /-?\d+(\.\d+)?/,

    // MDX uses BOTH double-quoted string literals and single-quoted calc /
    // named-set expression bodies (``AS '{...}'``). The committed grammar only
    // recognised double quotes, so every single-quoted WITH MEMBER/SET body set
    // has_error.
    string_literal: $ => token(choice(
      /"([^"]|"")*"/,
      /'([^']|'')*'/,
    )),

    // Line (// and --) and block (/* */) comments — all valid SSAS MDX.
    comment: $ => token(choice(
      seq("//", /[^\n]*/),
      seq("--", /[^\n]*/),
      seq("/*", /[^*]*\*+([^/*][^*]*\*+)*/, "/"),
    )),
  },
});

function ci(word) {
  return new RegExp(
    word.split("").map(c =>
      /[a-zA-Z]/.test(c) ? `[${c.toLowerCase()}${c.toUpperCase()}]` : c
    ).join("")
  );
}

function commaSep1(rule) {
  return seq(rule, repeat(seq(",", rule)));
}

function memberAccess($, value) {
  return prec.left(5, choice(
    seq(
      field("value", value),
      ".",
      field("member", $.item_access_name),
      "(",
      repeat(choice($.axis_token, ",", ":")),
      ")",
    ),
    ...[
      $.count_access_name,
      $.name_access_name,
      $.caption_access_name,
      $.unique_name_access_name,
      $.level_access_name,
      $.hierarchy_access_name,
      $.members_access_name,
      $.all_members_access_name,
    ].map(member => seq(
      field("value", value),
      ".",
      field("member", member),
    )),
    seq(
      field("value", value),
      ".",
      field("member", $.properties_access_name),
      "(",
      repeat(choice($.string_literal, $.identifier)),
      ")",
    ),
  ));
}
