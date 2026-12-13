module Memory(
    input wire clock,
    input wire write_enable,
    input wire [5:0] addr,
    input wire [31:0] write_data,
    input wire [3:0] write_mask,
    output wire [31:0] read_data
);
    wire [3:0] effective_mask = write_mask & {4{write_enable}};

    mem_64x32 mem_ext(
        .clock(clock),
        .addr(addr),
        .write_data(write_data),
        .byte_mask(effective_mask),
        .read_data(read_data)
    );
endmodule
