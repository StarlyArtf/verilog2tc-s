module wide_adder128(input [127:0] a, b, output [127:0] y);
    assign y = a + b;
endmodule

module wide_arithmetic256(input [255:0] a, b, input [1:0] op, output [255:0] y, output lt);
    assign y = op[1] ? (op[0] ? a | b : a & b) : (op[0] ? a - b : a + b);
    assign lt = a < b;
endmodule

module wide_register256(input clk, rst, en, input [255:0] d, output reg [255:0] q = 0);
    always @(posedge clk) if (rst) q <= 0;
    else if (en) q <= d;
endmodule

module wide_shifter128(input [127:0] a, input [7:0] amount, output [127:0] y);
    assign y = a >> amount;
endmodule

module wide_datapath(input [127:0] a, b, output [127:0] y);
    wide_adder128 add(a, b, y);
endmodule
