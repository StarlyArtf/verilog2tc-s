module wide_dynamic_select (
    input  [3:0]  index,
    input  [31:0] value_0,
    input  [31:0] value_1,
    input  [31:0] value_2,
    input  [31:0] value_3,
    input  [31:0] value_4,
    input  [31:0] value_5,
    input  [31:0] value_6,
    input  [31:0] value_7,
    input  [31:0] value_8,
    input  [31:0] value_9,
    input  [31:0] value_10,
    input  [31:0] value_11,
    input  [31:0] value_12,
    input  [31:0] value_13,
    input  [31:0] value_14,
    input  [31:0] value_15,
    output [31:0] result
);
    wire [15:0][31:0] values = {
        value_15, value_14, value_13, value_12,
        value_11, value_10, value_9, value_8,
        value_7, value_6, value_5, value_4,
        value_3, value_2, value_1, value_0
    };

    assign result = values[index];
endmodule

module wide_dynamic_width24 (
    input  [2:0]  index,
    input  [23:0] value_0,
    input  [23:0] value_1,
    input  [23:0] value_2,
    input  [23:0] value_3,
    input  [23:0] value_4,
    output [23:0] result
);
    wire [4:0][23:0] values = {
        value_4, value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule

module wide_dynamic_five (
    input  [2:0]  index,
    input  [15:0] value_0,
    input  [15:0] value_1,
    input  [15:0] value_2,
    input  [15:0] value_3,
    input  [15:0] value_4,
    output [15:0] result
);
    wire [4:0][15:0] values = {
        value_4, value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule

module wide_dynamic_seventeen (
    input  [4:0] index,
    input  [7:0] value_0,
    input  [7:0] value_1,
    input  [7:0] value_2,
    input  [7:0] value_3,
    input  [7:0] value_4,
    input  [7:0] value_5,
    input  [7:0] value_6,
    input  [7:0] value_7,
    input  [7:0] value_8,
    input  [7:0] value_9,
    input  [7:0] value_10,
    input  [7:0] value_11,
    input  [7:0] value_12,
    input  [7:0] value_13,
    input  [7:0] value_14,
    input  [7:0] value_15,
    input  [7:0] value_16,
    output [7:0] result
);
    wire [16:0][7:0] values = {
        value_16, value_15, value_14, value_13,
        value_12, value_11, value_10, value_9,
        value_8, value_7, value_6, value_5,
        value_4, value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule

module wide_static_slices (
    input  [31:0] value_0,
    input  [31:0] value_1,
    input  [31:0] value_2,
    input  [31:0] value_3,
    input  [31:0] value_4,
    input  [31:0] value_5,
    input  [31:0] value_6,
    input  [31:0] value_7,
    input  [31:0] value_8,
    input  [31:0] value_9,
    input  [31:0] value_10,
    input  [31:0] value_11,
    input  [31:0] value_12,
    input  [31:0] value_13,
    input  [31:0] value_14,
    input  [31:0] value_15,
    output [7:0]  byte_cross_32,
    output [15:0] half_cross_64,
    output [31:0] word_cross_128,
    output [63:0] qword_cross_256
);
    wire [511:0] values = {
        value_15, value_14, value_13, value_12,
        value_11, value_10, value_9, value_8,
        value_7, value_6, value_5, value_4,
        value_3, value_2, value_1, value_0
    };

    assign byte_cross_32 = values[29 +: 8];
    assign half_cross_64 = values[61 +: 16];
    assign word_cross_128 = values[125 +: 32];
    assign qword_cross_256 = values[253 +: 64];
endmodule

module wide_dynamic_window (
    input  [6:0]  offset,
    input  [63:0] low,
    input  [63:0] high,
    output [31:0] result
);
    wire [127:0] data = {high, low};
    assign result = data[offset +: 32];
endmodule

module wide_dynamic_bits (
    input  [3:0] index,
    input  value_0,
    input  value_1,
    input  value_2,
    input  value_3,
    input  value_4,
    input  value_5,
    input  value_6,
    input  value_7,
    input  value_8,
    input  value_9,
    input  value_10,
    input  value_11,
    input  value_12,
    input  value_13,
    input  value_14,
    input  value_15,
    output result
);
    wire [15:0][0:0] values = {
        value_15, value_14, value_13, value_12,
        value_11, value_10, value_9, value_8,
        value_7, value_6, value_5, value_4,
        value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule

module wide_dynamic_words64 (
    input  [2:0]  index,
    input  [63:0] value_0,
    input  [63:0] value_1,
    input  [63:0] value_2,
    input  [63:0] value_3,
    input  [63:0] value_4,
    input  [63:0] value_5,
    input  [63:0] value_6,
    input  [63:0] value_7,
    output [63:0] result
);
    wire [7:0][63:0] values = {
        value_7, value_6, value_5, value_4,
        value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule

module wide_dynamic_signed (
    input  signed [2:0] offset,
    input  [63:0] low,
    input  [63:0] high,
    output [31:0] result
);
    wire [127:0] data = {high, low};
    assign result = data[offset +: 32];
endmodule

module wide_reduce_compare (
    input  [63:0] left_low,
    input  [63:0] left_high,
    input  [63:0] right_low,
    input  [63:0] right_high,
    output equal,
    output less,
    output any_bit,
    output all_bits,
    output parity
);
    wire [127:0] left = {left_high, left_low};
    wire [127:0] right = {right_high, right_low};
    assign equal = left == right;
    assign less = left < right;
    assign any_bit = |left;
    assign all_bits = &left;
    assign parity = ^left;
endmodule

module wide_dynamic_three (
    input  [1:0] index,
    input  [7:0] value_0,
    input  [7:0] value_1,
    input  [7:0] value_2,
    output [7:0] result
);
    wire [2:0][7:0] values = {value_2, value_1, value_0};
    assign result = values[index];
endmodule

module wide_dynamic_ten (
    input  [3:0] index,
    input  [7:0] value_0,
    input  [7:0] value_1,
    input  [7:0] value_2,
    input  [7:0] value_3,
    input  [7:0] value_4,
    input  [7:0] value_5,
    input  [7:0] value_6,
    input  [7:0] value_7,
    input  [7:0] value_8,
    input  [7:0] value_9,
    output [7:0] result
);
    wire [9:0][7:0] values = {
        value_9, value_8, value_7, value_6, value_5,
        value_4, value_3, value_2, value_1, value_0
    };
    assign result = values[index];
endmodule
