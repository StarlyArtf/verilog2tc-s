module ram_compare_full(
    input wire clk,
    input wire we,
    input wire [3:0] mask,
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
        if (we)
            mem[addr] <= wdata;
    end
endmodule
