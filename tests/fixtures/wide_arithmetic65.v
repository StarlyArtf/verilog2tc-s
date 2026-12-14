module wide_arithmetic65(
    input wire [64:0] a,
    input wire [64:0] b,
    output wire [64:0] product,
    output wire [64:0] quotient,
    output wire [64:0] remainder
);
    assign product = a * b;
    assign quotient = a / b;
    assign remainder = a % b;
endmodule
