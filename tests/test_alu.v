// Comprehensive 16-bit ALU exercising ALL arithmetic, comparison, shift/rotate,
// and bitwise TC primitives (including peephole fusions: inc, neg, nand, nor, xnor, rol, ror).
module full_alu (
    input  [15:0] a,
    input  [15:0] b,
    input  [4:0]  op,
    output reg [15:0] y,
    output        eq_flag,
    output        ltu_flag,
    output        lts_flag
);
    wire [3:0] sh = b[3:0];
    wire [15:0] rol_res = (sh == 0) ? a : ((a << sh) | (a >> (16 - sh)));
    wire [15:0] ror_res = (sh == 0) ? a : ((a >> sh) | (a << (16 - sh)));

    assign eq_flag  = (a == b);
    assign ltu_flag = (a < b);
    assign lts_flag = ($signed(a) < $signed(b));

    always @(*) begin
        case (op)
            5'd0:  y = a + b;                                // add
            5'd1:  y = a - b;                                // add + neg
            5'd2:  y = a * b;                                // mul
            5'd3:  y = a / b;                                // div (unsigned)
            5'd4:  y = a % b;                                // mod (unsigned)
            5'd5:  y = a + 16'd1;                            // inc
            5'd6:  y = -a;                                   // neg
            5'd7:  y = a << sh;                              // lsl
            5'd8:  y = a >> sh;                              // lsr
            5'd9:  y = $signed(a) >>> sh;                    // asr
            5'd10: y = rol_res;                              // rol (auto-matched!)
            5'd11: y = ror_res;                              // ror (auto-matched!)
            5'd12: y = a & b;                                // and_word
            5'd13: y = a | b;                                // or_word
            5'd14: y = a ^ b;                                // xor_word
            5'd15: y = ~a;                                   // not_word
            5'd16: y = ~(a & b);                             // nand_word (fused!)
            5'd17: y = ~(a | b);                             // nor_word  (fused!)
            5'd18: y = ~(a ^ b);                             // xnor_word (fused!)
            default: y = a;
        endcase
    end
endmodule
