// One asynchronous read, one rising-edge write. Addressed in words.
module native_ram (
    input wire clk, we,
    input wire [7:0] read_addr, write_addr,
    input wire [31:0] data,
    output wire [31:0] q
);
    reg [31:0] mem [0:255];
    integer i;
    initial for (i = 0; i < 256; i = i + 1) mem[i] = 0;

    always @(posedge clk)
        if (we) mem[write_addr] <= data;

    assign q = mem[read_addr];
endmodule
