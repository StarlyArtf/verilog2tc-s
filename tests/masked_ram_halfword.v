module masked_ram_halfword(
    input wire clk,
    input wire we,
    input wire [1:0] mask,
    input wire [4:0] addr,
    input wire [31:0] wdata,
    output wire [31:0] rdata
);
    reg [31:0] mem [0:31];
    integer i;

    initial begin
        for (i = 0; i < 32; i = i + 1)
            mem[i] = 0;
    end

    assign rdata = mem[addr];

    always @(posedge clk) begin
        if (we) begin
            if (mask[0]) mem[addr][15:0] <= wdata[15:0];
            if (mask[1]) mem[addr][31:16] <= wdata[31:16];
        end
    end
endmodule
