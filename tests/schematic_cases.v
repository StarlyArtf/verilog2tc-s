
module attach_branches(input a, b, c, d, output y, z);
    assign y = (~a & b) ^ c;
    assign z = (a | c) & d;
endmodule

module full_adder(input a, b, carry_in, output sum, carry);
    wire p = a ^ b;
    assign sum = p ^ carry_in;
    assign carry = (a & b) | (p & carry_in);
endmodule

module ripple4(input [3:0] a, b, input carry_in, output [3:0] sum, output carry);
    wire [4:0] c;
    assign c[0] = carry_in;
    assign carry = c[4];
    for (genvar i = 0; i < 4; i = i + 1) begin : slice
        wire p = a[i] ^ b[i];
        assign sum[i] = p ^ c[i];
        assign c[i+1] = (a[i] & b[i]) | (p & c[i]);
    end
endmodule

module mux8(input [3:0] d0, d1, d2, d3, d4, d5, d6, d7,
            input s0, s1, s2, output [3:0] y);
    wire [3:0] a = s0 ? d1 : d0;
    wire [3:0] b = s0 ? d3 : d2;
    wire [3:0] c = s0 ? d5 : d4;
    wire [3:0] d = s0 ? d7 : d6;
    assign y = s2 ? (s1 ? d : c) : (s1 ? b : a);
endmodule

module bank8(input clk, we, input [7:0] data,
             output q0, q1, q2, q3, q4, q5, q6, q7);
    reg [7:0] bank = 0;
    for (genvar i = 0; i < 8; i = i + 1) begin : row
        always @(posedge clk)
            if (we) bank[i] <= data[i];
    end
    assign {q7, q6, q5, q4, q3, q2, q1, q0} = bank;
endmodule

