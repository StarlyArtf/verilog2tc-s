module masked_ram_loop(
    input wire clk,
    input wire we,
    input wire [7:0] mask,
    input wire [3:0] addr,
    input wire [63:0] wdata,
    output wire [63:0] rdata
);
    reg [63:0] mem [0:15];
    integer i;
    integer lane;

    initial begin
        for (i = 0; i < 16; i = i + 1)
            mem[i] = 0;
    end

    assign rdata = mem[addr];

    always @(posedge clk) begin
        if (we) begin
            for (lane = 0; lane < 8; lane = lane + 1) begin
                if (mask[lane])
                    mem[addr][lane * 8 +: 8] <= wdata[lane * 8 +: 8];
            end
        end
    end
endmodule
