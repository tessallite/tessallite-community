/**
 * Tree-sitter grammar for the DAX query language (Bug-10554).
 *
 * Reads what Power BI, DAX Studio and other tabular clients send:
 *   DEFINE (VAR name = expr | MEASURE table[name] = expr)...
 *   EVALUATE expr [ORDER BY expr [ASC|DESC], ...] [START AT value, ...]
 * Expressions are function calls of any name, column and measure references,
 * variables, literals, table and row constructors, VAR ... RETURN, and the
 * DAX operators by DAX precedence. Function names are not grammar rules: the
 * planner (src/dax/dax_plan.py) decides which functions it answers.
 * Specification: docs/architecture/architecture_dax-translation.md.
 */
const PREC = {
  var_block: 0,
  or: 1,
  and: 2,
  not: 3,
  compare: 4,
  concat: 5,
  add: 6,
  multiply: 7,
  sign: 8,
  power: 9,
};

module.exports = grammar({
  name: "dax",

  extras: $ => [/\s+/, $.comment],

  word: $ => $.identifier,

  rules: {
    source_file: $ => seq(optional($.define), repeat1($.evaluate)),

    define: $ => seq(kw("DEFINE"), repeat1(choice($.var_def, $.measure_def))),

    var_def: $ => seq(kw("VAR"), field("name", $.identifier), "=", field("value", $.expression)),

    measure_def: $ => seq(kw("MEASURE"), field("name", $.column_ref), "=", field("value", $.expression)),

    evaluate: $ => seq(
      kw("EVALUATE"),
      field("table", $.expression),
      optional($.order_by),
      optional($.start_at),
    ),

    order_by: $ => seq(kw("ORDER"), kw("BY"), commaSep1($.order_item)),

    order_item: $ => seq(field("key", $.expression), optional(field("direction", $.direction))),

    start_at: $ => seq(kw("START"), kw("AT"), commaSep1($.expression)),

    direction: $ => choice(kw("ASC"), kw("DESC")),

    expression: $ => choice(
      $.var_block,
      $.binary,
      $.unary,
      $.call,
      $.column_ref,
      $.table_name,
      $.identifier,
      $.number,
      $.string,
      $.table_constructor,
      $.row_constructor,
      $.paren,
    ),

    var_block: $ => prec.right(PREC.var_block, seq(
      repeat1(seq(kw("VAR"), field("name", $.identifier), "=", field("value", $.expression))),
      kw("RETURN"),
      field("result", $.expression),
    )),

    binary: $ => choice(
      prec.left(PREC.or, seq($.expression, field("operator", "||"), $.expression)),
      prec.left(PREC.and, seq($.expression, field("operator", "&&"), $.expression)),
      prec.left(PREC.compare, seq(
        $.expression,
        field("operator", choice("=", "==", "<>", "<", ">", "<=", ">=", $.in_keyword)),
        $.expression,
      )),
      prec.left(PREC.concat, seq($.expression, field("operator", "&"), $.expression)),
      prec.left(PREC.add, seq($.expression, field("operator", choice("+", "-")), $.expression)),
      prec.left(PREC.multiply, seq($.expression, field("operator", choice("*", "/")), $.expression)),
      prec.right(PREC.power, seq($.expression, field("operator", "^"), $.expression)),
    ),

    in_keyword: $ => kw("IN"),

    unary: $ => choice(
      prec(PREC.not, seq(field("operator", $.not_keyword), $.expression)),
      prec(PREC.sign, seq(field("operator", choice("-", "+")), $.expression)),
    ),

    not_keyword: $ => kw("NOT"),

    // An argument may be left out between commas (RANKX(t, e, , ASC)); the
    // commas stay in the tree so each argument keeps its position.
    call: $ => seq(
      field("function", $.identifier),
      "(",
      optional(seq(
        choice($.expression, $.direction),
        repeat(seq(",", optional(choice($.expression, $.direction)))),
      )),
      ")",
    ),

    paren: $ => seq("(", $.expression, ")"),

    // (v, w, ...) — one row of a multi-column table constructor.
    row_constructor: $ => seq("(", $.expression, ",", commaSep1($.expression), ")"),

    // {v, ...} or {(v, w), ...}
    table_constructor: $ => seq("{", commaSep($.expression), "}"),

    // 'Table'[Column], Table[Column] or [Name]; one token so a table name
    // followed by a bracket is never read as two expressions.
    column_ref: $ => token(seq(
      optional(seq(choice(/'([^']|'')+'/, /[A-Za-z_][A-Za-z0-9_]*/), /\s*/)),
      /\[([^\]]|\]\])+\]/,
    )),

    table_name: $ => /'([^']|'')+'/,

    identifier: $ => /[A-Za-z_][A-Za-z0-9_.]*/,

    number: $ => /(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?/,

    string: $ => /"([^"]|"")*"/,

    comment: $ => token(choice(
      seq("//", /[^\n]*/),
      seq("--", /[^\n]*/),
      seq("/*", /[^*]*\*+([^/*][^*]*\*+)*/, "/"),
    )),
  },
});

// Case-insensitive keyword that wins over an identifier spelled the same.
function kw(word) {
  return token(prec(1, new RegExp(
    word.split("").map(c => (/[a-zA-Z]/.test(c) ? `[${c.toLowerCase()}${c.toUpperCase()}]` : c)).join(""),
  )));
}

function commaSep(rule) {
  return optional(commaSep1(rule));
}

function commaSep1(rule) {
  return seq(rule, repeat(seq(",", rule)));
}
