module masked_ram_priority(
    input wire clk,
    input wire we_a,
    input wire we_b,
    input wire mask_a,
    input wire [1:0] mask_b,
    input wire [4:0] addr,
    input wire [31:0] data_a,
    input wire [31:0] data_b,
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
        if (we_a && mask_a)
            mem[addr][7:0] <= data_a[7:0];
        if (we_b) begin
            if (mask_b[0]) mem[addr][7:0] <= data_b[7:0];
            if (mask_b[1]) mem[addr][15:8] <= data_b[15:8];
        end
    end
endmodule
