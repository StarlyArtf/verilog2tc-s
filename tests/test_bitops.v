// Exercises TC bit-count (clz, ctz), rotate (rol, ror), switch (switch_word, switch_bit),
// mux_bit, and bit-slice/concat primitives.
module bitops_unit (
    input  [31:0] x,
    input  [4:0]  sh,
    input         en,
    input         sel,
    output [31:0] clz_out,
    output [31:0] ctz_out,
    output [31:0] rot_out,
    output [31:0] sw_out,
    output        bit_out
);
    wire [31:0] rol_w, ror_w;

    tc_clz #(.W(32)) u_clz (.a(x), .y(clz_out));
    tc_ctz #(.W(32)) u_ctz (.a(x), .y(ctz_out));
    tc_rol #(.W(32), .SW(5)) u_rol (.a(x), .sh(sh), .y(rol_w));
    tc_ror #(.W(32), .SW(5)) u_ror (.a(x), .sh(sh), .y(ror_w));

    assign rot_out = sel ? ror_w : rol_w;

    tc_switch #(.W(32)) u_sw (.en(en), .a(rot_out), .y(sw_out));

    wire b0 = x[0] ^ x[31];
    wire b1 = ~(x[1] & x[2]);
    assign bit_out = sel ? b1 : b0;
endmodule
