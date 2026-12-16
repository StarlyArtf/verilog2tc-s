module ConditionalALU(
    input [15:0] a, b, c, d, x, y,
    input enable, select,
    output [15:0] quotient, remainder, mac, result
);
    wire [15:0] divisor = enable ? b : 16'd1;
    wire [15:0] shared = select ? (x / y) : c;
    assign result = select ? (shared + 16'd1) : -shared;
    assign quotient = a / divisor;
    assign remainder = a % divisor;
    assign mac = a * (enable ? c : 16'd0) + b * (enable ? d : 16'd0);
endmodule
