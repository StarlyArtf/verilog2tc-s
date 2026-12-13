module ALU (
    input        clock,
    input        reset,
    input  [3:0] io_types,
    input  [31:0] io_s1,
    input  [31:0] io_s2,
    output [31:0] io_out
);
    wire [62:0] _io_out_T_11 = {31'h0, io_s1} << io_s2[4:0];
    wire [31:0] _GEN = 27'h0 | io_s2[4:0];
    wire [15:0][31:0] _GEN_0 = {
        {32'h0},
        {32'h0},
        {32'h0},
        {32'h0},
        {32'h0},
        {32'h0},
        {$signed($signed(io_s1) >>> _GEN)},
        {io_s1 >> _GEN},
        {_io_out_T_11[31:0]},
        {31'h0, io_s1 < io_s2},
        {31'h0, $signed(io_s1) < $signed(io_s2)},
        {io_s1 ^ io_s2},
        {io_s1 | io_s2},
        {io_s1 & io_s2},
        {io_s1 - io_s2},
        {io_s1 + io_s2}
    };
    assign io_out = _GEN_0[io_types];
endmodule
