module masked_ram_big_endian(
    input wire clk,
    input wire we,
    input wire [3:0] mask,
    input wire [4:0] addr,
    input wire [31:0] wdata,
    output wire [31:0] rdata
);
    (* tc_little_endian = 0 *)
    reg [31:0] mem [0:31];
    integer i;

    initial begin
        for (i = 0; i < 32; i = i + 1)
            mem[i] = 0;
    end

    assign rdata = mem[addr];

    always @(posedge clk) begin
        if (we) begin
            if (mask[0]) mem[addr][7:0] <= wdata[7:0];
            if (mask[1]) mem[addr][15:8] <= wdata[15:8];
            if (mask[2]) mem[addr][23:16] <= wdata[23:16];
            if (mask[3]) mem[addr][31:24] <= wdata[31:24];
        end
    end
endmodule
