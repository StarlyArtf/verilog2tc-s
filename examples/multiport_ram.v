module multiport_ram(
    input wire clk, we_a, we_b,
    input wire [4:0] ra, rb, wa, wb,
    input wire [31:0] da, db,
    output wire [31:0] qa, qb
);
    reg [31:0] mem [0:31];
    integer i;
    initial for (i = 0; i < 32; i = i + 1) mem[i] = 0;

    assign qa = mem[ra];
    assign qb = mem[rb];

    always @(posedge clk) begin
        if (we_a) mem[wa] <= da;
        if (we_b) mem[wb] <= db;
    end
endmodule
