module DispatchALU(
    input [2:0] op,
    input [15:0] a,b,c,d,
    output [15:0] result
);
    assign result = ((op == 3'd1) ? a / b : 16'd0)
                  | ((op == 3'd2) ? a % b : 16'd0)
                  | ((op == 3'd3) ? a * b + c * d : 16'd0)
                  | ((op == 3'd4) ? a + c : 16'd0);
endmodule
